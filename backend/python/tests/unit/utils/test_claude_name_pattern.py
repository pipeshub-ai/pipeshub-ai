"""Which Claude names without a tier use adaptive thinking, and how long a long name takes."""
import time

import pytest

from app.utils.aimodels import _bedrock_anthropic_uses_adaptive_thinking


@pytest.mark.parametrize(("name", "adaptive"), [
    ("claude-4-6", True),
    ("anthropic.claude-4.7", True),
    ("us.anthropic.claude-v4_62", True),
    ("claude-4-5", False),
    ("claude-4-20250514", False),
    ("4-6-claude", False),  # the version stands before the name
    ("gpt-4-6", False),
])
def test_a_name_without_a_tier(name: str, adaptive: bool) -> None:
    assert _bedrock_anthropic_uses_adaptive_thinking(name) is adaptive


def test_a_name_that_repeats_claude_is_read_in_linear_time() -> None:
    def best(times: int) -> float:
        def once() -> float:
            start = time.process_time()
            _bedrock_anthropic_uses_adaptive_thinking("claude" * times)
            return time.process_time() - start
        return min(once() for _ in range(3))

    # Eight times the name takes about eight times as long; with ``claude.*`` it took sixty-four times.
    assert best(16_000) < 24 * max(best(2_000), 0.0005)
