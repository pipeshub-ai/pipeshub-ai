"""What a Private-mode chat request to a local server carries for prompt caching and its budget.

- **The conversation salt.** A local server reuses a slot's cached prompt for any request that starts the same way,
  and how fast it answers tells the caller how much was reused. So a request could learn whether another
  conversation began with a guessed text. llama.cpp has no salt parameter, so the salt is a line in the prompt:
  ``<conversation id=SALT/>``. The only text conversations may share is the system prompt's stable block, which the
  caller names (``declare_shared_prefix``) and which starts with the org's own salt line; the conversation salt goes
  right after it, before any per-request content (the request, who asks, attachments). A call that names no stable
  block, or whose first message does not start with it, gets the conversation salt first, so it shares nothing.
  Salts are added on the wire only (after every callback, ledger and trace has seen the request), never stored with
  the conversation and never logged.
- **llama.cpp's slot and cache fields:** ``id_slot`` from the slot lease, so the server never picks a slot by prompt
  similarity, and ``cache_prompt``.
- **The output limit**, lowered to the call's budget, never raised.

``cache_scope_line`` is the same kind of salt for a cloud provider's prompt cache (``app/agents/agent_loop/prompt_cache``),
keyed to the person a request is for.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from contextvars import ContextVar
from functools import cache
from typing import Any, Final

SALT_HEX_CHARS: Final = 32
_SALT_LABEL: Final = b"pipeshub/ai-mode/conversation-salt/v1"
OUTPUT_FIELDS: Final = ("max_completion_tokens", "max_tokens")
_SHARED: ContextVar[str | None] = ContextVar("pipeshub_ai_mode_shared_prefix", default=None)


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
    return _keyed_salt("chat-v1", org_id, conversation_id, asker_id)


def cache_scope_line(org_id: str, principal_id: str) -> str:
    """The line that opens a request's system prompt for a provider's prompt cache: keyed to one person of one org
    (or to the org alone for a prompt with no person, such as indexing), so no other's request starts with the same
    bytes and none can be served from this one's cache entry. Raises ``SaltSecretMissing`` without the deployment
    secret."""
    return f"<cache-scope id={_keyed_salt('provider-cache-v1', org_id, principal_id)}/>\n"


def random_cache_scope_line() -> str:
    """A ``cache_scope_line`` keyed to nothing: for a request whose scope line cannot be derived (no usable deployment
    secret). No other request starts with the same bytes, so a provider that caches prefixes on its own serves it to
    no one else; the call still runs, uncached."""
    return f"<cache-scope id={random_salt()}/>\n"


def _keyed_salt(*fields: str) -> str:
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


def declare_shared_prefix(stable: str) -> None:
    """Name the system prompt's stable block for the calls that follow in this context: the only text a local server
    may share between conversations. It must hold nothing of a request or the person asking."""
    _SHARED.set(stable or None)


def _org_salt() -> str | None:
    from app.ai_mode.runtime import call_org_id

    org = call_org_id()
    if not org:
        return None
    try:
        key = _salt_key()
    except SaltSecretMissing:
        return None
    return hmac.new(key, f"org-v1|{len(org)}:{org}".encode(), hashlib.sha256).hexdigest()[:SALT_HEX_CHARS]


def salt_messages(messages: list[Any], salt: str) -> tuple[bool, list[Any] | None]:
    """Add the salt lines in place. Returns whether the request is salted and, when part of it may be shared, the
    shared prefix messages (the org's salt line and the declared stable block). The conversation salt goes right
    after that block: in the same message when the turn's own content follows there, else first in the next message.
    Fails closed: a request whose first message does not start with the declared stable block gets the conversation
    salt first and shares nothing."""
    if not messages:
        return False, None
    first, stable, line = messages[0], _SHARED.get(), salt_line(salt)
    if (
        stable and isinstance(first, dict) and first.get("role") in ("system", "developer")
        and isinstance(first.get("content"), str) and first["content"].startswith(stable)
    ):
        org = _org_salt()
        if org is not None:
            head = {**first, "content": f"<organization id={org}/>\n" + stable}
            rest = first["content"][len(stable):].lstrip("\n")
            if rest:
                messages[0] = {**first, "content": head["content"] + "\n\n" + line + rest}
                return True, [head]
            messages[0] = head
            if len(messages) > 1 and _salt_at(messages, 1, line):
                return True, [head]
            return False, None
    return _salt_at(messages, 0, line), None


def _salt_at(messages: list[Any], index: int, line: str) -> bool:
    """The salt line first in message ``index``, before any text or image it holds."""
    message = messages[index]
    if not isinstance(message, dict):
        return False
    content = message.get("content")
    if isinstance(content, str):
        messages[index] = {**message, "content": line + content}
        return True
    if isinstance(content, list):
        messages[index] = {**message, "content": [{"type": "text", "text": line}, *content]}
        return True
    return False


def lower_output_limit(body: dict[str, Any], limit: int | None) -> None:
    """Lower every output-limit field ``body`` sets to ``limit``; set ``max_tokens`` when it sets none."""
    if limit is None:
        return
    present = [name for name in OUTPUT_FIELDS if isinstance(body.get(name), int)]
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


def reset_for_tests() -> None:
    _salt_key.cache_clear()
    _SHARED.set(None)
