# Copyright (c) 2026 PipesHub Inc.
# Licensed under the PipesHub Enterprise License. See the LICENSE file in this
# ee folder. Free for development, testing and evaluation. Production use needs
# a PipesHub licence key.

"""A former token account that leaves a project loses the grants on its own addresses (`_leaver_principals`)."""

from types import SimpleNamespace

from app.connectors.sources.gitlab.projects import ProjectsSync


def _sync(*, startup_id: str, startup: set[str], current: set[str], token: set[str], retired: dict[str, set[str]]) -> ProjectsSync:
    sync = object.__new__(ProjectsSync)
    sync.c = SimpleNamespace(
        _gitlab_user_id=startup_id, _gitlab_user_addresses=startup, _token_account_addresses=token,
        current_token_ids=lambda: current, retired_token_ids=lambda: set(retired),
        retired_token_addresses=lambda gid: retired.get(gid, set()),
    )
    return sync


async def test_the_start_up_account_retired_by_a_reauthorisation_loses_its_own_address() -> None:
    # Started as A (1), re-authorised as B (2): A's address is hers, not the token's.
    sync = _sync(startup_id="1", startup={"a@x.io"}, current={"2"}, token={"b@x.io"}, retired={"1": {"a@x.io"}})
    assert [p.email for p in await sync._leaver_principals("1")] == ["a@x.io"]


async def test_an_address_the_current_token_shows_is_never_withdrawn_as_a_leavers() -> None:
    # Still the start-up account: its addresses are the token's, whichever retired id also showed them.
    sync = _sync(startup_id="2", startup={"b@x.io"}, current={"2"}, token=set(), retired={"1": {"a@x.io", "b@x.io"}})
    assert [p.email for p in await sync._leaver_principals("1")] == ["a@x.io"]
    sync = _sync(startup_id="1", startup={"a@x.io"}, current={"2"}, token={"b@x.io"}, retired={"1": {"a@x.io", "b@x.io"}})
    assert [p.email for p in await sync._leaver_principals("1")] == ["a@x.io"]
