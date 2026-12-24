"""When the history cannot be fetched, what the file dates do: the rows of "when git cannot be used", for the dates.

A rate limit waits (no per-file API calls); a refusal that lasts (an unknown or revoked token, a project the account cannot
read or clone) hands the files to the per-file path, which runs under the call budget and page cap
(``tests/unit/connectors/sources/test_gitlab/test_git_dates_gitlab.py``).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from tests.integration.gitlab_simulated.git_dates_rig import C, DatesRig, make_rig
from tests.support.setpriv import needs_setpriv

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

pytestmark = [needs_setpriv]

COMMITS = [C(1, 1000, ops=[("a.py", b"a\n")]), C(2, 2000, parent=1, ops=[("a.py", b"b\n")])]


@pytest.fixture
async def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[DatesRig]:
    r, host = await make_rig(tmp_path, monkeypatch)
    try:
        yield r
    finally:
        await host.stop()


def _refuse(rig: DatesRig, cause: str) -> str | None:
    """Sets up the refusal; returns the token the connector uses (None: the rig's own)."""
    if cause == "rate_limited":
        rig.host.rate_limit_after = 0
    elif cause == "unauthorized":
        rig.world.tokens[rig.token].revoked = True
    elif cause == "not_found":
        return rig.world.add_token(rig.world.add_user("eve", "eve@example.test")).value  # may not even see the project
    elif cause == "forbidden":
        rig.project.repository_enabled = False  # readable project, no code
    return None


@pytest.mark.parametrize(
    ("cause", "action"),
    [("rate_limited", "defer"), ("unauthorized", "api"), ("not_found", "api"), ("forbidden", "api")],
)
async def test_history_refused(rig: DatesRig, cause: str, action: str) -> None:
    head = rig.put(COMMITS)
    token = _refuse(rig, cause)
    dates = rig.dates(token=token)
    try:
        out = await dates.dates_for(rig.project.id, rig.project.path_with_namespace, head, ["a.py"])
    finally:
        await dates.close()

    assert out.action == action, out
    assert out.dates == {}, "a refused history dates nothing"


async def test_a_refused_fetch_backs_off_and_keeps_its_verdict(rig: DatesRig) -> None:
    """The shared history skips the backfills after a failed fetch; the verdict of the failure stands meanwhile (a rate limit
    keeps waiting, it does not turn into the API path)."""
    head = rig.put(COMMITS)
    rig.host.rate_limit_after = 0
    dates = rig.dates()
    try:
        first = await dates.dates_for(rig.project.id, rig.project.path_with_namespace, head, ["a.py"])
        second = await dates.dates_for(rig.project.id, rig.project.path_with_namespace, head, ["a.py"])
    finally:
        await dates.close()

    assert (first.action, second.action) == ("defer", "defer")


async def test_a_fetch_the_next_sync_always_cancels_is_dated_by_the_api_path_after_a_few_runs(rig: DatesRig) -> None:
    """A first fetch longer than the gap between two syncs is cancelled by every next sync. The shared history counts each cancel
    as a failed fetch and skips the next backfills; a skip is not a verdict. After a few runs the per-file path (budgeted) must
    be offered, or a project whose history is slow to fetch is never dated."""
    import asyncio

    head = rig.put(COMMITS)
    dates = rig.dates()
    path = rig.project.path_with_namespace
    actions: list[str] = []
    try:
        for _ in range(6):
            rig.host.delay_s = 3600.0
            task = asyncio.ensure_future(dates.dates_for(rig.project.id, path, head, ["a.py"]))
            await asyncio.sleep(1.0)
            if task.done():
                actions.append(task.result().action)
                continue
            task.cancel()  # the next sync's cancel_timestamp_backfill
            await asyncio.gather(task, return_exceptions=True)
            actions.append("cancelled")
    finally:
        rig.host.delay_s = 0.0
        await dates.close()

    assert "api" in actions, f"never offered the per-file path: {actions}"
    assert actions.index("api") <= 3, f"too late: {actions}"


async def test_a_rate_limited_history_never_turns_into_the_api_path_however_often_it_waits(rig: DatesRig) -> None:
    head = rig.put(COMMITS)
    rig.host.rate_limit_after = 0
    dates = rig.dates()
    try:
        actions = [(await dates.dates_for(rig.project.id, rig.project.path_with_namespace, head, ["a.py"])).action for _ in range(5)]
    finally:
        await dates.close()
    assert actions == ["defer"] * 5
