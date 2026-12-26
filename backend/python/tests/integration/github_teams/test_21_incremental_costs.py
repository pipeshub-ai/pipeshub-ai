"""Cost and detection of incremental issue syncs: a quiet repository makes no number sweep and reads
one issues page, and a removal paired with a transfer-in or a new issue is still found."""

from typing import Any

import pytest

from app.config.constants.arangodb import Connectors
from app.connectors.core.base.sync_point.sync_point import (
    generate_record_sync_point_key,
)
from app.connectors.sources.github_teams.issue_reconciler import IssueReconciler
from tests.integration.github_teams.helpers import fail_from_nth

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]


def _sweeps(monkeypatch) -> list[int]:
    """Count IssueReconciler.reconcile calls (the number sweep)."""
    count: list[int] = []
    real = IssueReconciler.reconcile

    async def spy(self, *a, **k):  # noqa: ANN202
        count.append(1)
        return await real(self, *a, **k)
    monkeypatch.setattr(IssueReconciler, "reconcile", spy)
    return count


def _issue_pages(world, start: int) -> int:
    return len([c for c in world.api_calls(since=start) if c.path.endswith("/issues")])


# One /issues page for the issue listing, one for the pull request comment re-read.
QUIET_ISSUE_PAGES = 2


async def test_quiet_repo_with_newer_prs_makes_no_sweep_and_one_listing_page(world, org, monkeypatch) -> None:
    """Gate shape at small size: newest change an unedited issue, then 120 PRs after it (2 pages of stubs).
    Quiet syncs: no sweep, one issue listing page."""
    gh, repo = world.gh, org["repo"]
    for n in range(3):
        gh.add_issue(repo, f"Issue {n}")
    for n in range(120):
        gh.add_pull(repo, f"PR {n}")
    await world.sync()
    sweeps = _sweeps(monkeypatch)
    for _ in range(2):
        start = len(gh.calls)
        await world.sync()
        assert _issue_pages(world, start) == QUIET_ISSUE_PAGES
    assert sweeps == []
    assert (await world.diff()).clean()


async def test_listing_cut_short_after_pr_stub_pages_resumes_and_then_goes_quiet(world, org, monkeypatch) -> None:
    """Page 2 of the issues listing fails after page 1 (all PR stubs) moved the in-memory watermark.
    The resume reads the rest; nothing is lost; the next quiet sync reads one page."""
    gh, repo = world.gh, org["repo"]
    for n in range(5):
        gh.add_issue(repo, f"Issue {n}")
    await world.sync()
    for n in range(150):
        gh.add_pull(repo, f"PR {n}")
    late = gh.add_issue(repo, "Late issue")
    fault = fail_from_nth(world, "/issues", 2, status=502)
    await world.sync(expect_error=True)
    world.gh.faults.remove(fault)
    await world.sync()
    assert "Late issue" in await world.names("TICKET")
    assert (await world.diff()).clean()
    sweeps = _sweeps(monkeypatch)
    start = len(gh.calls)
    await world.sync()
    assert _issue_pages(world, start) == QUIET_ISSUE_PAGES
    assert sweeps == []
    del late


async def test_delete_plus_create_in_one_interval_removes_the_deleted(world, org) -> None:
    """Net-zero total: one deleted, one created. Created counts 1, so the sweep runs."""
    gh, repo = world.gh, org["repo"]
    keep = gh.add_issue(repo, "Keep")
    gone = gh.add_issue(repo, "Gone")
    await world.sync()
    gh.delete_issue(gone)
    gh.add_issue(repo, "New")
    await world.sync()
    assert await world.names("TICKET") == sorted([keep.title, "New"])
    assert (await world.diff()).clean()


async def test_delete_plus_transfer_in_with_an_unedited_newest_issue(world, org) -> None:
    """D4-8 shape: an issue deleted and another transferred in during one interval; the newest
    change before the interval was a new, unedited issue (the usual case)."""
    gh, repo = world.gh, org["repo"]
    other = gh.add_repo(org["org"], "elsewhere")
    stranger = gh.add_issue(other, "Moved in")
    gone = gh.add_issue(repo, "Gone")
    gh.add_issue(repo, "Newest, unedited")
    await world.sync()
    gh.delete_issue(gone)
    gh.transfer_issue(stranger, repo)
    await world.sync()
    assert "Gone" not in await world.names("TICKET")
    assert (await world.diff()).clean()


async def test_delete_plus_transfer_in_with_an_edited_newest_issue(world, org) -> None:
    """D4-8 on base: the newest issue was edited after it was made, so base did not overcount either."""
    gh, repo = world.gh, org["repo"]
    other = gh.add_repo(org["org"], "elsewhere")
    stranger = gh.add_issue(other, "Moved in")
    gone = gh.add_issue(repo, "Gone")
    newest = gh.add_issue(repo, "Newest")
    gh.edit_issue(newest, title="Newest, edited")
    await world.sync()
    gh.delete_issue(gone)
    gh.transfer_issue(stranger, repo)
    await world.sync()
    assert "Gone" not in await world.names("TICKET")
    assert (await world.diff()).clean()


async def test_issue_made_in_the_checkpoint_second_after_the_total_plus_a_delete(world, org) -> None:
    """The handoff's open question: an issue created in the watermark's own second but after the
    previous total was read is not counted. A deletion in the same interval balances it."""
    gh, repo = world.gh, org["repo"]
    gone = gh.add_issue(repo, "Gone")
    newest = gh.add_issue(repo, "Newest")
    await world.sync()
    late = gh.add_issue(repo, "Same second")
    late.created_at = late.updated_at = newest.updated_at
    gh.delete_issue(gone)
    await world.sync()
    assert "Gone" not in await world.names("TICKET")


async def test_transfer_out_plus_transfer_in_with_an_unedited_newest_issue(world, org) -> None:
    """D4-8 with a transfer-out to a repository the audience cannot read: the moved issue must
    leave this repository's audience."""
    gh, repo = world.gh, org["repo"]
    secret = gh.add_repo(org["org"], "security-private")
    other = gh.add_repo(org["org"], "elsewhere")
    stranger = gh.add_issue(other, "Moved in")
    cve = gh.add_issue(repo, "CVE details")
    gh.add_issue(repo, "Newest, unedited")
    await world.sync()
    gh.transfer_issue(cve, secret)
    gh.transfer_issue(stranger, repo)
    await world.sync()
    assert "CVE details" not in await world.names("TICKET")
    diff = await world.diff()
    assert diff.clean(), diff


async def _rewrite_checkpoint(world, repo, **changes: Any) -> dict[str, Any]:  # noqa: ANN401
    """Replace the work-items checkpoint with the stored one plus ``changes`` (None drops a key)."""
    sp = world.connector.record_sync_point
    key = generate_record_sync_point_key(Connectors.GITHUB_TEAMS.value, f"{repo.id}-work-items", "")
    old = dict(await sp.read_sync_point(key) or {})
    old.update(changes)
    new = {k: v for k, v in old.items() if v is not None}
    await sp.delete_sync_point(key)
    await sp.create_sync_point(key, new)
    return new


async def test_first_sync_after_upgrade_finds_a_delete_beside_a_transfer_in(world, org) -> None:
    """The first sync after an upgrade reads a checkpoint with a total but no top number. A delete
    and a transfer-in in that interval leave the total unchanged; the fallback count must still
    sweep. Fails with a fallback that counts only issues created after the checkpoint second."""
    gh, repo = world.gh, org["repo"]
    other = gh.add_repo(org["org"], "elsewhere")
    stranger = gh.add_issue(other, "Moved in")
    gone = gh.add_issue(repo, "Gone")
    gh.add_issue(repo, "Newest, unedited")
    await world.sync()
    await _rewrite_checkpoint(world, repo, **{"issue_top_number": None})
    gh.delete_issue(gone)
    gh.transfer_issue(stranger, repo)
    await world.sync()
    assert "Gone" not in await world.names("TICKET")
    assert (await world.diff()).clean()


async def test_first_sync_after_upgrade_finds_a_delete_beside_a_same_second_issue(world, org) -> None:
    """As above, with an issue made in the checkpoint's own second after the old total was read."""
    gh, repo = world.gh, org["repo"]
    gone = gh.add_issue(repo, "Gone")
    newest = gh.add_issue(repo, "Newest")
    await world.sync()
    await _rewrite_checkpoint(world, repo, **{"issue_top_number": None})
    late = gh.add_issue(repo, "Same second")
    late.created_at = late.updated_at = newest.updated_at
    gh.delete_issue(gone)
    await world.sync()
    assert "Gone" not in await world.names("TICKET")


async def test_a_stored_top_that_is_not_a_number_does_not_stop_the_sync(world, org) -> None:
    """Only a damaged or hand-edited store holds one; comparing it with an int must not raise."""
    gh, repo = world.gh, org["repo"]
    gh.add_issue(repo, "One")
    await world.sync()
    await _rewrite_checkpoint(world, repo, **{"issue_top_number": "1"})
    gh.add_issue(repo, "Two")
    await world.sync()
    assert await world.names("TICKET") == ["One", "Two"]
