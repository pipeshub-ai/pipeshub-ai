"""What the Confluence simulator suites accept as the notifications of a connector's first sync.

That sync tells the person who set the connector up, once, that they see what its account
sees. The check has to want exactly that notice, or a connector that stops sending it, sends
it twice or sends something else beside it would pass.
"""

from __future__ import annotations

from typing import Any

import pytest
from connectors.confluence import confluence_sim as sim

pytestmark = pytest.mark.unit

NAME, ACCOUNT = "confluence-sim-1a2b3c", "sync@example.com"
_ids = iter(range(1000))


def _notice(title: str, message: str) -> dict[str, Any]:
    return {"_id": next(_ids), "title": f"{NAME}: {title}", "message": message}


def _account_view(account: str = ACCOUNT) -> dict[str, Any]:
    return _notice("You see what the connector's account sees",
                   f"You can see what {account} can see in this connector, because it signs in as that account.")


@pytest.fixture
def inbox(monkeypatch: pytest.MonkeyPatch) -> sim.Inbox:
    monkeypatch.setenv("CONFLUENCE_TEST_EMAIL", ACCOUNT)
    monkeypatch.setattr(sim, "NOTICE_WAIT_SEC", 0)
    monkeypatch.setattr(sim, "NO_NOTICE_GRACE_SEC", 0)
    box = sim.Inbox("http://localhost", NAME, token="t")
    box.sent = []
    monkeypatch.setattr(box, "all", lambda: list(box.sent))
    return box


async def test_the_one_time_notice_is_wanted_once_and_never_again(inbox: sim.Inbox) -> None:
    inbox.sent = [_account_view()]
    assert await inbox.expect_first_sync(0, "first sync") == []
    assert await inbox.expect(0, "next sync") == []

    inbox.sent.append(_account_view())
    with pytest.raises(AssertionError, match=r"later sync: expected 0 notification\(s\) from the connector, got 1"):
        await inbox.expect(0, "later sync")


async def test_what_else_the_first_sync_reports_is_returned_without_it(inbox: sim.Inbox) -> None:
    paused = _notice("sync paused, Atlassian API quota used up", "The sync stopped before it finished")
    inbox.sent = [paused, _account_view()]
    assert await inbox.expect_first_sync(1, "quota") == [paused]


@pytest.mark.parametrize("sent", [
    [],
    [_account_view(), _account_view()],
    [_account_view("someone.else@example.com")],
    [_notice("sync finished with problems", "Space X: couldn't read the page list")],
], ids=["missing", "twice", "another-account", "only-a-problem"])
async def test_a_missing_repeated_or_wrong_notice_fails(inbox: sim.Inbox, sent: list[dict[str, Any]]) -> None:
    inbox.sent = sent
    with pytest.raises(AssertionError, match="first sync: expected one notice that the creator sees what sync@example.com sees"):
        await inbox.expect_first_sync(0, "first sync")


async def test_a_problem_a_clean_first_sync_reports_fails(inbox: sim.Inbox) -> None:
    inbox.sent = [_account_view(), _notice("sync finished with problems", "Space X: couldn't read the page list")]
    with pytest.raises(AssertionError, match=r"first sync: expected 0 notification\(s\) .* got 1: .*sync finished with problems"):
        await inbox.expect_first_sync(0, "first sync")
