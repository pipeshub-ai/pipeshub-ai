"""The rules that decide when a member missing from the configured project's member list loses their link: which
links are never judged, how two reads must relate, the mass hold, and what a failure leaves behind."""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace

import pytest
from gitlab_store_fakes import (
    FakeCheckpointStore,
    FakeConfigService,
    FakeRecordsDb,
    user_key,
)

from app.connectors.core.base.data_processor.source_accounts import _account_id
from app.connectors.sources.atlassian.core.people import WITHDRAW_HOLD_KEY
from app.connectors.sources.gitlab.leavers import (
    ABSENCE_KEY,
    ABSENCE_RECORD_MAX_AGE_MS,
    HOLD_STALE,
    HOLD_TOLD_KEY,
    READ_GAP_MS,
    SCOPE_NARROWED_KEY,
    LeaverWithdrawal,
    _covers,
)
from app.services.notification.types import NotificationOutcome

CONNECTOR = "gitlab-conn-1"
PROJECT = "acme/web"
MINUTE = 60_000
T0 = 1_800_000_000_000


class World:
    """One connector's stores and the state a run's member read leaves on the user step."""

    def __init__(self) -> None:
        self.db = FakeRecordsDb()
        self.points = FakeCheckpointStore()
        self.config = FakeConfigService({})
        self.config.configs[SCOPE_NARROWED_KEY.format(connector_id=CONNECTOR)] = True
        self.problems: list[str] = []
        self.notices: list[dict] = []
        self.tokens = {"1"}
        self.remembered: set[str] | None = {"1"}
        self.addresses: dict[str, set[str]] = {}
        self.token_known = True
        self.creator_token_view = False
        self.now = T0
        self.notice_outcomes: list[NotificationOutcome] = []

    def link(self, email: str, source_id: str) -> None:
        self.db.links[email] = source_id

    def connector(self) -> SimpleNamespace:
        world = self

        async def notify(**kwargs) -> None:
            world.notices.append(kwargs)

        async def notify_and_wait(**kwargs) -> NotificationOutcome:
            outcome = world.notice_outcomes.pop(0) if world.notice_outcomes else NotificationOutcome.SENT
            if outcome is NotificationOutcome.SENT:
                world.notices.append(kwargs)
            return outcome

        return SimpleNamespace(
            connector_id=CONNECTOR, created_by="creator-1", data_entities_processor=self.db,
            config_service=self.config, record_sync_point=self.points, run_state=SimpleNamespace(rejected=None),
            _token_account_known=self.token_known, _remembered_token_ids=self.remembered,
            _creator_token_view=self.creator_token_view, current_token_ids=lambda: set(world.tokens),
            retired_token_ids=lambda: None if world.remembered is None else world.remembered - world.tokens,
            retired_token_addresses=lambda gid: set(world.addresses.get(gid, set())),
            note_sync_problem=self.problems.append, notify=notify, notify_and_wait=notify_and_wait,
            _notification_title=lambda event: event,
        )

    async def run(self, members: set[str], *, listed: set[str] | None = None, started: int | None = None,
                  ended: int | None = None, complete: bool = True, project: str = PROJECT,
                  refused: bool = False) -> None:
        """One run whose project read began ``started`` and ended ``ended`` (default: ten minutes after the last)."""
        if started is None:
            self.now += 10 * MINUTE
            started = self.now
        ended = started + 1_000 if ended is None else ended
        users = SimpleNamespace(
            c=self.connector(), logger=logging.getLogger("gitlab-leavers"), _member_ids_complete=complete,
            _configured_projects=[project], _project_rows_complete=True, _project_member_ids=set(members),
            _project_read_started=started, _project_read_ended=ended,
            _members_refused=refused, _members_unread=not complete and not refused,
        )
        await LeaverWithdrawal(users, set(listed if listed is not None else members)).run()

    def absent(self) -> set[str]:
        return set(json.loads((self.points.points.get(ABSENCE_KEY) or {}).get("ids") or "[]"))


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World()
    import app.connectors.sources.gitlab.leavers as leavers

    monkeypatch.setattr(leavers, "get_epoch_timestamp_in_ms", lambda: w.now + 2_000)
    return w


class TestWithdrawLeavers:
    async def test_a_hold_that_cannot_be_read_withdraws_nobody_and_says_so(
            self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
        import app.connectors.sources.gitlab.leavers as leavers

        async def unreadable(*_a: object, **_k: object) -> None:
            raise ConnectionError("sync point store down")

        monkeypatch.setattr(leavers, "absent_accounts_due", unreadable)
        for sid in ("2", "3", "4"):
            world.link(f"u{sid}@example.com", sid)
        await world.run({"1", "2", "3"})
        await world.run({"1", "2", "3"})

        assert world.db.withdrawals == []
        assert world.problems and all(p.startswith("members who left: not removed") for p in world.problems)
        assert world.notices == [], "one user is missing: nothing says many are"

    async def test_a_failed_profile_read_keeps_the_ids_complete(self, world: World) -> None:
        # The member rows named bob's id; only his profile (and so his address) could not be read. He is no leaver.
        world.link("bob@example.com", "3")
        for _ in range(3):
            await world.run({"1", "3"})
        assert world.db.withdrawals == []
        assert world.absent() == set()

    async def test_token_ids_and_stand_ins_are_kept(self, world: World) -> None:
        world.tokens = {"1", "9"}
        world.link("owner@example.com", "9")          # the creator standing in for the token's account
        world.link("old@example.com", "creator_7")    # an earlier stand-in
        world.link("bob@example.com", "3")
        for _ in range(2):
            await world.run({"1"})
        assert world.db.withdrawn_ids() == ["3"]

    async def test_possible_creator_stubs_are_withdrawn_as_stand_ins(self, world: World) -> None:
        # owner@ (who authenticated and created the connector) holds a stub on a token id no longer named.
        world.link("owner@example.com", "7")
        world.link("bob@example.com", "3")
        for _ in range(2):
            await world.run({"1"})
        assert sorted(world.db.withdrawn_ids(drop_grants=True)) == sorted(
            ["3", f"creator_stale_{user_key('owner@example.com')}"])

    async def test_a_stub_on_a_former_token_id_goes_as_a_stand_in(self, world: World) -> None:
        # Token id 7 signed in as root@ before; a link on it under another address was never root's own account.
        world.remembered, world.addresses = {"1", "7"}, {"7": {"root@example.com"}}
        world.link("root@example.com", "7")
        world.link("intern@example.com", "7")
        for _ in range(2):
            await world.run({"1"})
        stub = f"creator_stale_{user_key('intern@example.com')}"
        assert sorted(world.db.withdrawn_ids(drop_grants=True)) == sorted(["7", stub])
        assert _account_id(stub) is None, "a stand-in leaves no evidence that the address held account 7"

    async def test_a_former_token_id_with_no_known_address_sends_every_link_as_a_stand_in(self, world: World) -> None:
        world.remembered = {"1", "7"}
        world.link("root@example.com", "7")
        for _ in range(2):
            await world.run({"1"})
        assert world.db.withdrawn_ids(drop_grants=True) == [f"creator_stale_{user_key('root@example.com')}"]

    async def test_a_former_token_holder_still_a_member_keeps_their_link(self, world: World) -> None:
        world.remembered, world.addresses = {"1", "7"}, {"7": {"root@example.com"}}
        world.link("root@example.com", "7")
        for _ in range(3):
            await world.run({"1", "7"})
        assert world.db.withdrawals == []

    @pytest.mark.parametrize(("refused", "reported"), [(True, False), (False, True)])
    async def test_only_an_unread_member_list_is_reported(self, world: World, refused: bool, reported: bool) -> None:
        # A project GitLab refused for good is already named to the admin; any other cut is a sync problem.
        world.link("bob@example.com", "3")
        for _ in range(2):
            await world.run({"1"}, complete=False, refused=refused)
        assert world.db.withdrawals == []
        assert bool(world.problems) is reported

    async def test_a_failed_identity_read_withdraws_nobody(self, world: World) -> None:
        world.link("owner@example.com", "7")
        world.link("bob@example.com", "3")
        world.db.fail_identity_reads = True
        for _ in range(2):
            await world.run({"1"})
        assert world.db.withdrawals == []
        assert world.problems

    async def test_the_creator_with_the_tokens_view_keeps_their_link(self, world: World) -> None:
        world.creator_token_view = True
        world.link("owner@example.com", "7")
        for _ in range(3):
            await world.run({"1"})
        assert world.db.withdrawals == []

    async def test_many_absent_wait_for_three_agreeing_runs(self, world: World) -> None:
        gone = {str(i) for i in range(100, 112)}
        for sid in gone:
            world.link(f"u{sid}@example.com", sid)
        for sid in ("2", "3"):
            world.link(f"u{sid}@example.com", sid)

        await world.run({"1", "2", "3"} | gone)
        await world.run({"1", "2", "3"})
        await world.run({"1", "2", "3"})
        assert world.db.withdrawals == [], "12 of 14 at once: held"
        assert len(world.notices) == 1, "told once per hold"
        assert world.points.points[HOLD_TOLD_KEY]["told"] is True

        await world.run({"1", "2", "3"})
        assert set(world.db.withdrawn_ids(drop_grants=True)) == gone
        assert len(world.notices) == 1

    async def test_a_hold_notice_the_broker_did_not_take_is_sent_by_the_next_held_run(self, world: World) -> None:
        gone = {str(i) for i in range(100, 112)}
        for sid in (*gone, "2"):
            world.link(f"u{sid}@example.com", sid)
        world.notice_outcomes = [NotificationOutcome.FAILED]

        await world.run({"1", "2"})
        assert world.notices == [] and not (world.points.points.get(HOLD_TOLD_KEY) or {}).get("told")
        await world.run({"1", "2"})
        assert len(world.notices) == 1
        assert world.points.points[HOLD_TOLD_KEY]["told"] is True

    async def test_a_hold_counts_no_read_behind_a_discarded_record(self, world: World) -> None:
        gone = {str(i) for i in range(100, 112)}
        for sid in (*gone, "2"):
            world.link(f"u{sid}@example.com", sid)
        await world.run({"1", "2"})
        world.now += ABSENCE_RECORD_MAX_AGE_MS + MINUTE
        await world.run({"1", "2"})
        await world.run({"1", "2"})
        assert world.db.withdrawals == [], "two fresh reads: the stale one does not count towards the hold"
        assert world.points.points[WITHDRAW_HOLD_KEY]["seen"] == 2

        await world.run({"1", "2"})
        assert set(world.db.withdrawn_ids(drop_grants=True)) == gone

    async def test_a_hold_not_cleared_for_a_discarded_record_is_cleared_by_the_next_run(
            self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
        gone = {str(i) for i in range(100, 112)}
        for sid in (*gone, "2"):
            world.link(f"u{sid}@example.com", sid)
        await world.run({"1", "2"})
        await world.run({"1", "2"})
        assert world.points.points[WITHDRAW_HOLD_KEY]["seen"] == 2
        write = world.points.update_sync_point
        failures = [1]

        async def flaky(key: str, data: dict, **kwargs: object) -> None:
            if key == WITHDRAW_HOLD_KEY and data.get("seen") == 0 and failures:
                failures.pop()
                raise ConnectionError("sync point store down")
            await write(key, data, **kwargs)

        monkeypatch.setattr(world.points, "update_sync_point", flaky)
        world.now += ABSENCE_RECORD_MAX_AGE_MS + MINUTE
        await world.run({"1", "2"})
        assert world.problems and world.points.points[ABSENCE_KEY][HOLD_STALE] is True
        await world.run({"1", "2"})
        await world.run({"1", "2"})
        assert world.db.withdrawals == [], "the hold counts only the reads since it was cleared"

        await world.run({"1", "2"})
        assert set(world.db.withdrawn_ids(drop_grants=True)) == gone

    async def test_a_changed_set_restarts_the_hold_and_a_few_end_it(self, world: World) -> None:
        first = {str(i) for i in range(100, 112)}
        for sid in (*first, "113", "2"):
            world.link(f"u{sid}@example.com", sid)
        await world.run({"1", "2", "113"})
        await world.run({"1", "2", "113"})
        await world.run({"1", "2"})                         # 113 also gone: another set, the count starts again
        await world.run({"1", "2"})
        assert world.db.withdrawals == []

        # Most come back: one missing is no mass absence, and it is withdrawn once two reads agree.
        await world.run({"1", "2"} | first)
        assert world.points.points[HOLD_TOLD_KEY]["told"] is False
        assert world.db.withdrawn_ids() == ["113"]

    async def test_a_failed_withdrawal_is_reported_and_retried(self, world: World) -> None:
        world.link("bob@example.com", "3")
        world.db.fail_withdrawals = 1
        await world.run({"1"})
        await world.run({"1"})
        assert world.db.withdrawals == []
        assert world.problems

        await world.run({"1"})
        assert world.db.withdrawn_ids(drop_grants=True) == ["3"]

    async def test_a_failed_link_read_is_reported(self, world: World) -> None:
        world.link("bob@example.com", "3")
        world.db.fail_link_reads = True
        await world.run({"1"})
        assert world.problems and world.db.withdrawals == []

    async def test_an_older_concurrent_run_withdraws_nothing(self, world: World) -> None:
        world.link("bob@example.com", "3")
        await world.run({"1"}, started=T0 + 60 * MINUTE)
        # A run that began reading before the stored read began, and finished after it.
        await world.run({"1"}, started=T0 + 30 * MINUTE)
        assert world.db.withdrawals == []
        assert json.loads(world.points.points[ABSENCE_KEY]["ids"]) == ["3"]
        assert world.points.points[ABSENCE_KEY]["readStarted"] == T0 + 60 * MINUTE

    async def test_overlapping_runs_are_not_two_reads(self, world: World) -> None:
        many = {str(i) for i in range(100, 112)}
        for sid in (*many, "3"):
            world.link(f"u{sid}@example.com", sid)
        start = T0 + 60 * MINUTE
        await world.run({"1"}, started=start, ended=start + 5 * MINUTE)
        # Began while the first was still reading: the same offset shift can have hidden the same rows from both.
        await world.run({"1"}, started=start + 4 * MINUTE, ended=start + 8 * MINUTE)
        assert world.db.withdrawals == []
        assert int((world.points.points.get("withdrawals_held") or {}).get("seen") or 0) <= 1, \
            "an overlapping read adds nothing to the hold"

    async def test_reads_a_minute_apart_still_confirm_a_leaver(self, world: World) -> None:
        """A one-minute schedule: each read starts less than the gap after the last one ended."""
        world.link("bob@example.com", "3")
        start = T0 + 60 * MINUTE
        for run in range(3):
            await world.run({"1"}, started=start + run * MINUTE, ended=start + run * MINUTE + 1_000)
        assert world.db.withdrawn_ids(drop_grants=True) == ["3"], "the first and third reads are far enough apart"

    async def test_a_member_a_too_close_read_lists_is_not_confirmed_by_a_later_one(self, world: World) -> None:
        world.link("bob@example.com", "3")
        start = T0 + 60 * MINUTE
        await world.run({"1"}, started=start, ended=start + 1_000)
        await world.run({"1", "3"}, started=start + MINUTE, ended=start + MINUTE + 1_000)
        await world.run({"1"}, started=start + 2 * MINUTE, ended=start + 2 * MINUTE + 1_000)
        assert world.db.withdrawals == []

    @pytest.mark.parametrize("reset_fails", [False, True])
    async def test_a_close_read_listing_held_members_restarts_the_hold(
            self, world: World, monkeypatch: pytest.MonkeyPatch, reset_fails: bool) -> None:
        gone = {str(i) for i in range(100, 112)}
        for sid in (*gone, "2", "3"):
            world.link(f"u{sid}@example.com", sid)
        cleared = {"accounts": "[]", "seen": 0, "since": 0}
        write = world.points.update_sync_point
        failures = [1] if reset_fails else []

        async def flaky(key: str, data: dict, **kwargs: object) -> None:
            if key == WITHDRAW_HOLD_KEY and data == cleared and failures:
                failures.pop()
                raise ConnectionError("sync point store down")
            await write(key, data, **kwargs)

        monkeypatch.setattr(world.points, "update_sync_point", flaky)
        start = T0 + 60 * MINUTE
        present = {"1", "2", "3"}
        for minute, members in ((0, present), (1, present | gone), (2, present), (4, present)):
            await world.run(members, started=start + minute * MINUTE, ended=start + minute * MINUTE + 1_000)
            if minute == 1:
                assert bool(world.problems) is reset_fails
                assert bool(world.points.points[ABSENCE_KEY].get(HOLD_STALE)) is reset_fails
        assert HOLD_STALE not in world.points.points[ABSENCE_KEY]
        assert world.db.withdrawals == [], "the close read listed them: two fresh reads since are not three"

        await world.run(present, started=start + 6 * MINUTE, ended=start + 6 * MINUTE + 1_000)
        assert set(world.db.withdrawn_ids(drop_grants=True)) == gone

    async def test_a_read_within_the_gap_counts_as_overlapping(self, world: World) -> None:
        world.link("bob@example.com", "3")
        start = T0 + 60 * MINUTE
        await world.run({"1"}, started=start, ended=start + 1_000)
        await world.run({"1"}, started=start + 1_000 + READ_GAP_MS, ended=start + 2 * READ_GAP_MS)
        assert world.db.withdrawals == []

    @pytest.mark.parametrize("change", ["project", "age", "garbled"])
    async def test_a_stale_or_foreign_absence_record_is_discarded(self, world: World, change: str) -> None:
        world.link("bob@example.com", "3")
        project = "acme/other" if change == "project" else PROJECT
        await world.run({"1"})
        if change == "project":
            await world.run({"1"}, project=project)
        elif change == "age":
            world.now += ABSENCE_RECORD_MAX_AGE_MS + MINUTE
            await world.run({"1"})
        else:
            world.points.points[ABSENCE_KEY]["ids"] = "not json"
            await world.run({"1"})
        assert world.db.withdrawals == [], "no previous read to agree with"
        await world.run({"1"}, project=project)
        assert world.db.withdrawn_ids() == ["3"]

    async def test_a_read_still_counts_after_a_project_is_taken_out_of_the_selection(self, world: World) -> None:
        """Absent from every project of the larger selection is absent from every project of the smaller one."""
        world.link("bob@example.com", "3")
        await world.run({"1"}, project="acme/api,acme/web")
        await world.run({"1"}, project=PROJECT)
        assert world.db.withdrawn_ids() == ["3"]

    async def test_a_read_does_not_count_after_a_project_is_added(self, world: World) -> None:
        """The added project's members have been read once: one read is no proof."""
        world.link("bob@example.com", "3")
        await world.run({"1"}, project=PROJECT)
        await world.run({"1"}, project="acme/api,acme/web")
        assert world.db.withdrawals == []
        await world.run({"1"}, project="acme/api,acme/web")
        assert world.db.withdrawn_ids() == ["3"]

    async def test_a_slow_schedule_keeps_the_record_for_two_intervals(self, world: World) -> None:
        world.config.configs[f"/services/connectors/{CONNECTOR}/config"] = {
            "sync": {"selectedStrategy": "SCHEDULED", "scheduledConfig": {"intervalMinutes": 14 * 24 * 60}},
        }
        world.link("bob@example.com", "3")
        await world.run({"1"})
        world.now += 3 * ABSENCE_RECORD_MAX_AGE_MS  # longer than one interval, shorter than two
        await world.run({"1"})
        assert world.db.withdrawn_ids() == ["3"]

    async def test_a_slow_schedule_still_discards_a_record_older_than_two_intervals(self, world: World) -> None:
        world.config.configs[f"/services/connectors/{CONNECTOR}/config"] = {
            "sync": {"selectedStrategy": "SCHEDULED", "scheduledConfig": {"intervalMinutes": 14 * 24 * 60}},
        }
        world.link("bob@example.com", "3")
        await world.run({"1"})
        world.now += 4 * ABSENCE_RECORD_MAX_AGE_MS + MINUTE
        await world.run({"1"})
        assert world.db.withdrawals == []

    async def test_an_unknown_token_account_withdraws_nothing(self, world: World) -> None:
        world.link("bob@example.com", "3")
        world.token_known = False
        for _ in range(3):
            await world.run({"1"})
        assert world.db.withdrawals == []
        assert ABSENCE_KEY not in world.points.points

    async def test_unread_remembered_token_ids_withdraw_nothing(self, world: World) -> None:
        world.link("bob@example.com", "3")
        world.remembered = None
        for _ in range(3):
            await world.run({"1"})
        assert world.db.withdrawals == []

    async def test_an_incomplete_member_read_withdraws_nothing(self, world: World) -> None:
        world.link("bob@example.com", "3")
        for _ in range(3):
            await world.run({"1"}, complete=False)
        assert world.db.withdrawals == []
        assert ABSENCE_KEY not in world.points.points

    async def test_an_unreadable_scope_marker_stops_the_run(self, world: World) -> None:
        world.link("bob@example.com", "3")
        world.config.fail_paths.add(SCOPE_NARROWED_KEY.format(connector_id=CONNECTOR))
        for _ in range(2):
            await world.run({"1"})
        assert world.db.withdrawals == []
        assert world.problems

    async def test_a_refused_scope_marker_save_is_reported_and_narrows_nobody_twice(self, world: World) -> None:
        marker = SCOPE_NARROWED_KEY.format(connector_id=CONNECTOR)
        del world.config.configs[marker]
        saved = world.config.create_config_if_absent

        async def refused(path: str, value: object, **kwargs: object) -> bool:
            if path == marker:
                raise ConnectionError("config store unavailable")
            return await saved(path, value, **kwargs)

        world.config.create_config_if_absent = refused
        world.link("u20@example.com", "20")
        await world.run({"1"}, listed={"1", "20"})
        assert marker not in world.config.configs
        assert any("scope was narrowed could not be saved" in p for p in world.problems)

        world.config.create_config_if_absent = saved
        await world.run({"1"}, listed={"1", "20"})
        assert len(world.db.withdrawals) == 1, "the unlinked user is not linked, so not unlinked again"
        assert len(world.notices) == 1
        assert world.config.configs[marker] is True

    async def test_scope_narrowing_runs_once_in_chunks(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
        import app.connectors.sources.gitlab.leavers as leavers

        monkeypatch.setattr(leavers, "WITHDRAW_CHUNK", 2)
        del world.config.configs[SCOPE_NARROWED_KEY.format(connector_id=CONNECTOR)]
        outside = {"20", "21", "22"}
        for sid in (*outside, "3"):
            world.link(f"u{sid}@example.com", sid)
        await world.run({"1", "3"}, listed={"1", "3"} | outside)

        assert [len(users) for users, dropped in world.db.withdrawals] == [2, 1]
        assert all(not dropped for _, dropped in world.db.withdrawals)
        assert all(sid.startswith("creator_stale_") for sid in world.db.withdrawn_ids())
        assert world.absent() == set()
        assert world.config.configs[SCOPE_NARROWED_KEY.format(connector_id=CONNECTOR)] is True


def test_an_earlier_read_counts_only_when_it_named_every_project_read_now() -> None:
    """A read with no project list on record (an older run) never stands in for this one."""
    assert _covers("g/a,g/b", "g/a") and _covers("g/a", "g/a")
    assert not _covers("g/a", "g/a,g/b")
    assert not _covers(None, "g/a") and not _covers(1, "g/a")
