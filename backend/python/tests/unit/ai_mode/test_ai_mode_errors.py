"""What chat and indexing make of an AI mode that cannot be decided: nothing is sent on a guess."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from app.ai_mode.errors import (
    AiModeNotUnderstoodError,
    AiModeUnavailable,
    for_chat,
    for_indexing,
)
from app.exceptions.indexing_exceptions import (
    AISettingsUnavailableError,
    DocumentProcessingError,
)
from app.services.messaging.error_classifier import (
    MessageErrorClassifier,
    MessageErrorType,
)
from app.utils import error_class
from app.utils.llm import LLMNotConfiguredError, LLMUnavailableError

if TYPE_CHECKING:
    from app.ai_mode.resolver import AiModeResolver


def _raised(mapper, kind: str) -> BaseException:
    cause = AiModeUnavailable(kind)  # type: ignore[arg-type]
    try:
        raise mapper(cause) from cause
    except Exception as exc:
        return exc


def test_chat_answers_an_unreadable_mode_as_an_outage_with_nothing_sent() -> None:
    exc = _raised(for_chat, "transient")
    assert isinstance(exc, LLMUnavailableError)
    assert exc.sent is False and exc.requests == 0
    assert "nothing was sent" in str(exc)


def test_chat_answers_an_unknown_mode_as_an_admin_visible_configuration_error() -> None:
    exc = _raised(for_chat, "unknown_mode")
    assert isinstance(exc, LLMNotConfiguredError)
    assert "Workspace → AI Models" in str(exc)


def test_indexing_retries_an_unreadable_mode_with_backoff() -> None:
    exc = _raised(for_indexing, "transient")
    assert isinstance(exc, AISettingsUnavailableError)
    assert not isinstance(exc, DocumentProcessingError)  # a DocumentProcessingError is final; this must be retried
    assert error_class.retry_later(exc)


def test_indexing_fails_the_record_with_a_reason_on_an_unknown_mode_and_does_not_retry() -> None:
    exc = _raised(for_indexing, "unknown_mode")
    assert isinstance(exc, AiModeNotUnderstoodError)
    assert isinstance(exc, DocumentProcessingError)
    assert not error_class.retry_later(exc)


@pytest.mark.parametrize(("kind", "retried"), [("transient", True), ("unknown_mode", False)])
def test_the_broker_classifier_agrees(kind: str, retried: bool) -> None:
    exc = _raised(for_indexing, kind)
    expected = MessageErrorType.TRANSIENT if retried else MessageErrorType.TERMINAL
    assert MessageErrorClassifier.classify_by_exception(exc) == expected


def test_the_unmapped_error_classes_itself() -> None:
    assert error_class.classify_error(AiModeUnavailable("transient")) == "unavailable"
    assert error_class.classify_error(AiModeUnavailable("unknown_mode")) == "misconfigured"


# --- the entry points: how a caller reaches the mode -----------------------------------------------------------------


class _FailingConfig:
    def __init__(self, document: object = None, fail: Exception | None = None) -> None:
        self.document, self.fail = document, fail

    def add_change_listener(self, listener: object) -> None:
        pass

    def change_feed_seen_at(self) -> float | None:
        return None

    async def publish_change_heartbeat(self) -> None:
        pass

    async def get_config(self, key: str, **kwargs: object) -> object:
        if self.fail is not None:
            raise self.fail
        return self.document


def _resolver(config: _FailingConfig) -> AiModeResolver:
    from app.ai_mode.resolver import AiModeResolver

    return AiModeResolver(config, env_mode=None)  # type: ignore[arg-type]


UNREADABLE = _FailingConfig(fail=ConnectionError("kv down"))
UNKNOWN = _FailingConfig({"aiMode": {"mode": "not-a-mode"}})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("config", "entry", "raised", "retried"),
    [
        (UNREADABLE, "resolve_for_chat", LLMUnavailableError, None),
        (UNKNOWN, "resolve_for_chat", LLMNotConfiguredError, None),
        (UNREADABLE, "resolve_for_indexing", AISettingsUnavailableError, True),
        (UNKNOWN, "resolve_for_indexing", AiModeNotUnderstoodError, False),
    ],
    ids=["chat-unreadable", "chat-unknown", "indexing-unreadable", "indexing-unknown"],
)
async def test_each_entry_point_maps_an_undecidable_mode(config, entry, raised, retried) -> None:
    with pytest.raises(raised) as caught:
        await getattr(_resolver(config), entry)("org-1")
    assert isinstance(caught.value.__cause__, AiModeUnavailable)
    if retried is not None:
        assert error_class.retry_later(caught.value) is retried


@pytest.mark.asyncio
async def test_chat_never_sees_an_unreadable_mode_as_sent() -> None:
    with pytest.raises(LLMUnavailableError) as caught:
        await _resolver(UNREADABLE).resolve_for_chat("org-1")
    assert caught.value.sent is False


def test_callers_outside_the_package_use_an_entry_point() -> None:
    """``resolve`` raises ``AiModeUnavailable``, which no chat or indexing handler knows: code outside app/ai_mode
    calls ``resolve_for_chat`` or ``resolve_for_indexing`` instead."""
    import ast
    from pathlib import Path

    app = Path(__file__).resolve().parents[3] / "app"
    offenders = []
    for path in app.rglob("*.py"):
        relative = path.relative_to(app).as_posix()
        if relative.startswith("ai_mode/"):
            continue
        source = path.read_text(encoding="utf-8")
        if "app.ai_mode" not in source:
            continue
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Attribute) and node.attr == "resolve" and isinstance(node.ctx, ast.Load):
                offenders.append(f"{relative}:{node.lineno}")
            if isinstance(node, ast.ExceptHandler) and "AiModeUnavailable" in ast.unparse(node.type or ast.Pass()):
                offenders.append(f"{relative}:{node.lineno} catches AiModeUnavailable")
    assert offenders == []
