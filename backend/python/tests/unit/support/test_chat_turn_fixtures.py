"""``stable`` renames the asker's own cache scope and leaves any other as it was sent, so a recording shows a wrong one."""
from __future__ import annotations

import pytest

from app.agents.agent_loop.prompt_cache.principal import cache_principal
from app.ai_mode.cache_params import cache_scope_line
from tests.support.chat_turn_fixtures import asker_scope_line, stable


def test_the_askers_own_scope_is_renamed() -> None:
    assert stable(f"{asker_scope_line().strip()} rest") == "<cache-scope id=ASKER/> rest"


@pytest.mark.parametrize(("org", "user"), [("org-1", "user-2"), ("org-2", "user-1")])
def test_another_askers_scope_stays_as_it_was_sent(org: str, user: str) -> None:
    line = cache_scope_line(org, cache_principal({"userId": user})).strip()
    assert line and line != asker_scope_line().strip()
    assert stable(f"{line} rest") == f"{line} rest"
