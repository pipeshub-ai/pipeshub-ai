"""The store move covers the whole install: the only scope this build has, and every other one refused before anything runs."""
from dataclasses import dataclass

import pytest

from app import edition
from app.migrations.store_migrate.scope import (
    INSTALL,
    ScopeNotSupported,
    require_all,
    resolve,
)


def test_the_default_scope_is_the_whole_install() -> None:
    assert resolve(None) is INSTALL
    assert edition.migration_scope(None) is INSTALL
    assert (INSTALL.id(), INSTALL.org_ids()) == ("install", "all")
    require_all(INSTALL)


def test_a_named_scope_is_refused() -> None:
    with pytest.raises(ScopeNotSupported, match="whole install"):
        resolve("org-1")


@dataclass(frozen=True)
class _Some:
    def id(self) -> str:
        return "some"

    def org_ids(self) -> frozenset[str]:
        return frozenset({"org-1"})


def test_a_stage_refuses_a_scope_that_is_not_the_whole_install() -> None:
    with pytest.raises(ScopeNotSupported, match="some"):
        require_all(_Some())
