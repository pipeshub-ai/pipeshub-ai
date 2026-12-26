"""S3 and MinIO: buckets the key cannot read, buckets that fail, versions, reindex of a gone object, console links.

A key that can list buckets it may not read is common on AWS (one IAM user, many
buckets). Such a bucket is skipped with one notification for the run, gets no
empty group in the browse tree, and does not stop the full sync's cleanup.
"""

import asyncio
import logging
from unittest.mock import AsyncMock

import pytest
from object_store_behaviour_fakes import (
    BUCKET,
    FakeCheckpointStore,
    FakeConfigService,
    FakeObjectStore,
    FakeRecordsDb,
    Response,
    idle_write,
    make_connector,
    run_full_sync_task,
    runner_graph,
    sync_fails,
    sync_refused,
)

from app.connectors.core.base.connector.connector_service import (
    BaseConnector,
    ConnectorInitError,
)
from app.connectors.core.registry.filters import load_connector_filters
from app.services.notification.types import NotificationSeverity
from tests.support.log_capture import assert_text_free, logged_line

DENIED = ["logs-1", "logs-2"]


@pytest.fixture(params=["s3", "minio"])
def kind(request: pytest.FixtureRequest) -> str:
    return request.param


@pytest.fixture
def connector(
    kind: str, store: FakeObjectStore, db: FakeRecordsDb, checkpoints: FakeCheckpointStore, config: FakeConfigService,
) -> BaseConnector:
    """No bucket chosen: the sync takes every bucket the key can list; two of them it may not read."""
    connector = make_connector(kind, store, db, checkpoints, config)
    connector.bucket_name = None
    for name in DENIED:
        connector.data_source.add_bucket(name)
        connector.data_source.denied.add(name)
    connector.notify = AsyncMock()
    return connector


def notices(connector: BaseConnector) -> list[dict]:
    return [c.kwargs for c in connector.notify.await_args_list]


class TestUnreadableBuckets:
    @pytest.mark.asyncio
    async def test_one_warning_names_every_skipped_bucket(self, connector, store, db) -> None:
        store.put("a.txt")

        await connector.run_sync()

        sent = notices(connector)
        assert len(sent) == 1, sent
        assert sent[0]["severity"] == NotificationSeverity.WARNING
        assert all(name in sent[0]["message"] for name in DENIED)
        assert "Bucket Names filter" in sent[0]["message"]
        assert "s3:ListBucket and s3:GetObject" in sent[0]["message"]
        assert f"{BUCKET}/a.txt" in db.paths()

    @pytest.mark.asyncio
    async def test_a_bucket_it_cannot_read_gets_no_group(self, connector, store, db) -> None:
        store.put("a.txt")

        await connector.run_sync()

        assert set(db.record_groups) == {BUCKET}

    @pytest.mark.asyncio
    async def test_an_empty_readable_bucket_still_gets_its_group(self, connector, db) -> None:
        await connector.run_sync()

        assert set(db.record_groups) == {BUCKET}

    @pytest.mark.asyncio
    async def test_buckets_never_read_do_not_stop_the_full_sync_cleanup(self, connector, store) -> None:
        store.put("a.txt")

        await connector.run_sync()

        assert connector.full_sync_coverage().complete

    @pytest.mark.asyncio
    async def test_a_bucket_that_loses_access_keeps_its_records_and_the_cleanup_waits(self, connector, store, db) -> None:
        store.put("a.txt")
        await connector.run_sync()
        connector.data_source.denied.add(BUCKET)

        await sync_refused(connector.run_sync)

        assert f"{BUCKET}/a.txt" in db.paths()
        assert db.deleted == []
        assert not connector.full_sync_coverage().complete

    @pytest.mark.asyncio
    async def test_a_full_resync_with_every_bucket_refused_ends_and_owes_no_full_sync(
        self, connector, store, db, monkeypatch,
    ) -> None:
        from app.connectors.core.constants import ConnectorStateKeys
        from app.connectors.core.sync import sync_runner

        monkeypatch.setattr(sync_runner, "_INCOMPLETE_FULL_SYNC_RETRYING", set())
        store.put("a.txt")
        await connector.run_sync()
        connector.data_source.denied.add(BUCKET)
        connector.notify = AsyncMock()
        graph = runner_graph()

        await run_full_sync_task(connector, graph)  # the refusal is a skipped bucket, not a failed run

        assert not idle_write(graph).get(ConnectorStateKeys.PENDING_FULL_SYNC)
        graph.unlink_nodes_missed_by_full_sync.assert_not_awaited()
        assert f"{BUCKET}/a.txt" in db.paths()
        message = connector.notify.await_args.kwargs["message"]
        assert f"{BUCKET} (AccessDenied)" in message and connector.access_grant_hint in message

    @pytest.mark.asyncio
    async def test_a_chosen_bucket_it_cannot_read_is_an_error(self, connector, config) -> None:
        config.set_selection("buckets", [DENIED[0]])

        await sync_refused(connector.run_sync)

        sent = notices(connector)
        assert len(sent) == 1, sent
        assert sent[0]["severity"] == NotificationSeverity.ERROR
        assert "Bucket Names filter" not in sent[0]["message"]

    @pytest.mark.asyncio
    async def test_an_incremental_run_also_sends_one_notice_and_writes_no_group(self, connector, store, db) -> None:
        store.put("a.txt")

        await connector.run_incremental_sync()

        assert len(notices(connector)) == 1
        assert db.record_groups == {}


class TestFailedBuckets:
    @pytest.mark.asyncio
    async def test_a_source_listing_failure_is_reported_once_and_the_run_goes_on(self, connector, store, db) -> None:
        connector.data_source.denied.clear()
        store.put("a.txt")
        broken = connector.data_source.stores[DENIED[0]]
        broken.fail_page = 0

        await connector.run_sync()

        sent = notices(connector)
        assert [n["title"].split(": ", 1)[1] for n in sent] == ["Some buckets could not be listed"]
        # The code only: the source's own message text stays out of notifications.
        assert f"{DENIED[0]} (ServiceUnavailable)" in sent[0]["message"]
        assert "service unavailable" not in sent[0]["message"]
        assert f"{BUCKET}/a.txt" in db.paths()

    @pytest.mark.asyncio
    async def test_a_bucket_that_fails_here_is_reported_and_the_run_ends_partial_after_the_others(
        self, connector, store, db,
    ) -> None:
        connector.data_source.denied.clear()
        connector.data_source.stores[DENIED[0]].put("b.txt")
        store.put("a.txt")
        sync_bucket = connector._sync_bucket

        async def save_fails_in_one_bucket(name: str) -> None:
            if name == DENIED[0]:
                raise RuntimeError("graph unavailable")
            await sync_bucket(name)

        connector._sync_bucket = save_fails_in_one_bucket

        await connector.run_sync()  # another bucket synced: partial, not failed

        sent = notices(connector)
        assert [n["title"].split(": ", 1)[1] for n in sent] == ["Some buckets failed to sync"]
        assert f"{DENIED[0]} (RuntimeError)" in sent[0]["message"]
        assert f"{BUCKET}/a.txt" in db.paths()
        assert not connector.full_sync_coverage().complete

    @pytest.mark.asyncio
    async def test_an_empty_bucket_whose_listing_fails_keeps_the_cleanup_waiting(self, connector, db) -> None:
        """Its stored group is not written this run, so a complete run would unlink the group's edges."""
        connector.data_source.denied.clear()
        await connector.run_sync()
        assert DENIED[0] in db.record_groups
        connector.data_source.stores[DENIED[0]].fail_page = 0

        await connector.run_sync()

        assert not connector.full_sync_coverage().complete
        assert DENIED[0] in db.record_groups

    @pytest.mark.asyncio
    async def test_an_unsure_group_check_keeps_the_cleanup_waiting(self, connector, db) -> None:
        connector.data_source.denied.clear()
        await connector.run_sync()
        connector.data_source.stores[DENIED[0]].fail_page = 0
        db.failing.add("get_nodes_by_filters")

        await connector.run_sync()

        assert not connector.full_sync_coverage().complete

    @pytest.mark.asyncio
    async def test_a_failed_group_write_fails_the_run_and_is_not_called_a_listing_failure(
        self, connector, db,
    ) -> None:
        """Our own write failing while a bucket is listed: the bucket fails, not "could not be listed"."""
        connector.data_source.denied.clear()
        await connector.run_sync()
        assert BUCKET in db.record_groups
        db.failing.add("on_new_record_groups")
        connector.notify.reset_mock()

        with pytest.raises(RuntimeError, match="sync failed"):
            await connector.run_sync()

        assert [n["title"].split(": ", 1)[1] for n in notices(connector)] == ["Some buckets failed to sync"]
        assert not connector.full_sync_coverage().complete
        assert BUCKET in db.record_groups


class TestVersion:
    @pytest.mark.asyncio
    async def test_records_are_sent_at_version_zero_for_the_processor_to_number(
        self, connector, store, db, checkpoints,
    ) -> None:
        """The processor bumps a stored version only when the revision changed; S3 used to add one on every resend."""
        connector.data_source.denied.clear()
        store.put("a.txt")
        await connector.run_sync()
        # Without its checkpoint the next sync resends every unchanged object.
        checkpoints.sync_points.clear()
        db.written.clear()

        await connector.run_sync()
        store.put("a.txt", "new content")
        await connector.run_sync()

        assert db.written
        assert {r.version for r in db.records.values()} == {0}


class TestReindex:
    @pytest.fixture
    def stored(self, connector, store, db) -> BaseConnector:
        connector.data_source.denied.clear()
        store.put("gone.txt")
        store.put("kept.txt")
        db.reindex_existing_records = AsyncMock()
        return connector

    @pytest.mark.asyncio
    async def test_an_object_gone_from_the_bucket_is_not_reindexed(self, stored, store, db) -> None:
        await stored.run_sync()
        records = list(db.records.values())
        store.delete("gone.txt")
        written_before = list(db.written)

        await stored.reindex_records(records)

        queued = db.reindex_existing_records.await_args.args[0]
        assert {r.external_record_id for r in queued} == {f"{BUCKET}/kept.txt"}
        assert db.written == written_before

    @pytest.mark.asyncio
    async def test_a_failed_check_still_reindexes_and_logs_the_reason(self, stored, db, caplog) -> None:
        await stored.run_sync()
        records = list(db.records.values())
        stored.data_source.head_fails = "error"

        await stored.reindex_records(records)

        assert len(db.reindex_existing_records.await_args.args[0]) == len(records)
        assert "503" in caplog.text and "Service Unavailable" in caplog.text


@pytest.mark.asyncio
async def test_s3_console_links_encode_the_key() -> None:
    connector = make_connector("s3", FakeObjectStore(), FakeRecordsDb(), FakeCheckpointStore(), FakeConfigService())
    key = "Q1 reports/R&D #2+final.pdf"

    url = connector._generate_web_url(BUCKET, key)
    parent = connector._generate_parent_web_url(f"{BUCKET}/Q1 reports")

    assert url.endswith("?prefix=Q1%20reports/R%26D%20%232%2Bfinal.pdf")
    assert parent.endswith("?prefix=Q1%20reports/")


LEAKY = "AKIASECRETKEY0123 https://s3.internal.example arn:aws:iam::123456789012:user/x"


class TestOneBucketThatCannotBeChecked:
    """An unexpected raise in one bucket's access check does not fail the whole init while other buckets are readable.

    The data sources turn network errors into failed responses, which the access test already skips as one unreadable bucket. What can still
    raise is a malformed answer or a bug of ours; it is raised from the data source's listing here, as such a failure would be.
    """

    @staticmethod
    async def _choose(connector: BaseConnector, config: FakeConfigService, names: list[str]) -> None:
        """The buckets chosen in the filter, loaded as ``run_sync`` and ``init`` load them."""
        config.set_selection("buckets", names)
        await TestOneBucketThatCannotBeChecked._reload(connector)

    @staticmethod
    async def _reload(connector: BaseConnector) -> None:
        connector.sync_filters, connector.indexing_filters = await load_connector_filters(
            connector.config_service, connector.filter_key, connector.connector_id, connector.logger
        )

    @staticmethod
    def _raise_for(connector: BaseConnector, bad: set[str] | None = None, exc: type[Exception] = RuntimeError) -> list[str]:
        """The listing of the buckets in ``bad`` (every bucket when None) raises ``exc``; returns the buckets probed, in order."""
        real = connector.data_source.list_objects_v2
        probed: list[str] = []

        async def listing(**kwargs):  # noqa: ANN202
            probed.append(kwargs["Bucket"])
            if bad is None or kwargs["Bucket"] in bad:
                raise exc(LEAKY)
            return await real(**kwargs)

        connector.data_source.list_objects_v2 = listing
        return probed

    @staticmethod
    def _first(connector: BaseConnector, name: str) -> None:
        """``name`` leads the account's bucket list."""
        stores = connector.data_source.stores
        connector.data_source.stores = {name: stores[name], **{k: v for k, v in stores.items() if k != name}}

    @pytest.mark.asyncio
    async def test_a_chosen_bucket_whose_check_raises_is_warned_about_and_the_others_still_pass(self, connector, config, caplog) -> None:
        connector.data_source.add_bucket("flaky")
        await self._choose(connector, config, [BUCKET, "flaky"])
        self._raise_for(connector, {"flaky"})

        with caplog.at_level(logging.DEBUG):
            assert await connector.test_connection_and_access() is True

        sent = notices(connector)
        assert len(sent) == 1, sent
        assert sent[0]["severity"] == NotificationSeverity.WARNING
        assert "flaky" in sent[0]["message"]
        assert_text_free(caplog.records, "AKIASECRETKEY0123", "s3.internal.example", "arn:aws")
        assert "AKIASECRETKEY0123" not in str(sent)

    @pytest.mark.asyncio
    async def test_the_problem_of_a_check_that_raised_names_the_class_and_never_its_text(self, connector) -> None:
        self._raise_for(connector, {BUCKET})

        raised: list = []
        problem = await connector._checked_access_problem(BUCKET, "", raised)

        assert [b for b, _ in raised] == [BUCKET]

        assert "RuntimeError" in str(problem) and problem.code == "CheckFailed"
        assert "AKIASECRETKEY0123" not in str(problem) and "internal.example" not in str(problem)

    @pytest.mark.asyncio
    async def test_without_a_choice_a_raising_bucket_listed_first_does_not_stop_the_check(self, connector) -> None:
        connector.data_source.add_bucket("flaky")
        self._first(connector, "flaky")
        probed = self._raise_for(connector, {"flaky"})

        assert await connector.test_connection_and_access() is True
        assert probed[:2] == ["flaky", BUCKET], probed
        sent = notices(connector)
        assert len(sent) == 1 and "flaky" in sent[0]["message"], sent

    @pytest.mark.asyncio
    async def test_without_a_choice_checks_that_keep_raising_stop_after_a_few_probes(self, connector, caplog) -> None:
        for i in range(40):
            connector.data_source.add_bucket(f"b-{i:02d}")
        probed = self._raise_for(connector)

        with caplog.at_level(logging.DEBUG), pytest.raises(ConnectorInitError, match="could not check access .RuntimeError."):
            await connector.test_connection_and_access()

        assert len(probed) == 3, probed          # the check stops at the first readable bucket or after three raises, not after 40 probes
        # The third raise is the one the connection test logs; the two before it are logged once each, by bucket.
        lines = [r for r in caplog.records if r.getMessage() == "connector.bucket_access_check_failed"]
        assert [r.bucket for r in lines] == probed[:2], ([r.bucket for r in lines], probed)
        assert_text_free(caplog.records, "AKIASECRETKEY0123", "s3.internal.example")

    @pytest.mark.asyncio
    async def test_without_a_choice_two_buckets_that_both_raise_still_raise(self, connector) -> None:
        connector.data_source.hidden = {DENIED[1]}          # the account lists two buckets
        probed = self._raise_for(connector)

        with pytest.raises(ConnectorInitError, match="could not check access .RuntimeError."):
            await connector.test_connection_and_access()
        assert len(probed) == 2, probed

    @pytest.mark.asyncio
    async def test_when_every_chosen_bucket_raises_the_class_is_named_never_its_text_and_the_failure_line_stays_loud(
        self, connector, config, caplog,
    ) -> None:
        connector.data_source.add_bucket("flaky")
        await self._choose(connector, config, ["flaky"])
        self._raise_for(connector, {"flaky"}, exc=ConnectionError)      # a class whose failure line is a WARNING: the one that could drop to DEBUG

        with caplog.at_level(logging.DEBUG), pytest.raises(ConnectorInitError, match="could not check access .ConnectionError.") as refused:
            await connector.test_connection_and_access()

        assert "AKIASECRETKEY0123" not in str(refused.value) and "s3.internal.example" not in str(refused.value)
        assert "AKIASECRETKEY0123" not in str(notices(connector))
        assert_text_free(caplog.records, "AKIASECRETKEY0123", "s3.internal.example", "arn:aws")
        # The per-bucket line is an event; were it a failure line, the exception's own line below would drop to DEBUG.
        failed = [r for r in caplog.records if r.getMessage() == "connector.connection_test_failed"]
        assert failed and max(r.levelno for r in failed) >= logging.WARNING, [(r.levelname, r.getMessage()) for r in caplog.records]
        # One chosen bucket and it raised: that exception is the one the connection test logs, so no per-bucket line is written for it.
        assert not [r for r in caplog.records if r.getMessage() == "connector.bucket_access_check_failed"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("bug", [TypeError, AttributeError, KeyError])
    async def test_a_bug_of_ours_in_one_chosen_buckets_check_is_an_error_line_with_its_frames_and_none_of_its_text(
        self, connector, config, caplog, bug,
    ) -> None:
        connector.data_source.add_bucket("flaky")
        await self._choose(connector, config, [BUCKET, "flaky"])
        self._raise_for(connector, {"flaky"}, exc=bug)

        with caplog.at_level(logging.DEBUG):
            assert await connector.test_connection_and_access() is True

        lines = [r for r in caplog.records if r.getMessage() == "connector.bucket_access_check_failed"]
        assert len(lines) == 1 and lines[0].levelno == logging.ERROR, [(r.levelname, r.getMessage()) for r in caplog.records]
        assert "listing" in (lines[0].exc_text or ""), "the frames of the bug are written"
        assert_text_free(caplog.records, "AKIASECRETKEY0123", "s3.internal.example", "arn:aws")

    @pytest.mark.asyncio
    async def test_the_warning_for_a_check_that_raised_does_not_call_it_a_listing_failure(self, connector, config) -> None:
        connector.data_source.add_bucket("flaky")
        await self._choose(connector, config, [BUCKET, "flaky"])
        self._raise_for(connector, {"flaky"})

        assert await connector.test_connection_and_access() is True

        message = notices(connector)[0]["message"]
        assert "flaky (CheckFailed)" in message and "failed unexpectedly" in message
        assert "could not be listed" not in message and "RuntimeError" not in message and "AKIASECRETKEY0123" not in message

    @pytest.mark.asyncio
    async def test_another_unexpected_raise_in_one_chosen_buckets_check_is_a_warning(self, connector, config, caplog) -> None:
        connector.data_source.add_bucket("flaky")
        await self._choose(connector, config, [BUCKET, "flaky"])
        self._raise_for(connector, {"flaky"})

        with caplog.at_level(logging.DEBUG):
            assert await connector.test_connection_and_access() is True

        lines = [r for r in caplog.records if r.getMessage() == "connector.bucket_access_check_failed"]
        assert len(lines) == 1 and lines[0].levelno == logging.WARNING

    @pytest.mark.asyncio
    async def test_without_a_choice_a_buckets_failed_answer_between_raises_restarts_the_count(self, connector, caplog) -> None:
        """raise, raise, denied, raise, raise, readable: no three raises in a row, so the check reaches the readable bucket."""
        for name in ("r1", "r2", "r3", "r4"):
            connector.data_source.add_bucket(name)
        stores = connector.data_source.stores
        order = ["r1", "r2", DENIED[0], "r3", "r4", BUCKET]
        connector.data_source.stores = {name: stores[name] for name in order}      # the other denied bucket is not on the account
        probed = self._raise_for(connector, {"r1", "r2", "r3", "r4"}, exc=TypeError)

        with caplog.at_level(logging.DEBUG):
            assert await connector.test_connection_and_access() is True
        assert probed == order, probed
        lines = [r for r in caplog.records if r.getMessage() == "connector.bucket_access_check_failed"]
        assert sorted(r.bucket for r in lines) == ["r1", "r2", "r3", "r4"], [r.bucket for r in lines]
        assert all(r.levelno == logging.ERROR and "in listing" in (r.exc_text or "") for r in lines)
        sent = notices(connector)
        assert len(sent) == 1, sent
        assert all(f"{name} (CheckFailed)" in sent[0]["message"] for name in ("r1", "r2", "r3", "r4"))
        assert f"{DENIED[0]} (AccessDenied)" in sent[0]["message"]

    @pytest.mark.asyncio
    async def test_without_a_choice_the_stop_raises_the_exception_that_tipped_it_not_the_first_of_the_run(self, connector) -> None:
        for name in ("r1", "r2", "r3"):
            connector.data_source.add_bucket(name)
        connector.data_source.stores = {name: connector.data_source.stores[name] for name in ("r1", "r2", "r3")}
        raises = {"r1": RuntimeError, "r2": ValueError, "r3": LookupError}

        async def listing(**kwargs):  # noqa: ANN202
            raise raises[kwargs["Bucket"]](LEAKY)

        connector.data_source.list_objects_v2 = listing

        with pytest.raises(ConnectorInitError, match="could not check access .LookupError."):
            await connector.test_connection_and_access()

    @pytest.mark.asyncio
    async def test_a_bug_in_one_check_next_to_a_refusal_is_logged_with_its_frames_when_no_bucket_is_readable_chosen(
        self, connector, config, caplog,
    ) -> None:
        """No bucket is readable, one is refused and one raises: the test fails, and the bug is not left without its frames."""
        connector.data_source.add_bucket("flaky")
        await self._choose(connector, config, [DENIED[0], "flaky"])
        self._raise_for(connector, {"flaky"}, exc=TypeError)

        with caplog.at_level(logging.DEBUG), pytest.raises(ConnectorInitError) as refused:
            await connector.test_connection_and_access()

        assert "could not check access" not in str(refused.value), "the failure is the refusal, with the check named beside it"
        lines = [r for r in caplog.records if r.getMessage() == "connector.bucket_access_check_failed"]
        assert len(lines) == 1 and lines[0].levelno == logging.ERROR and "in listing" in (lines[0].exc_text or ""), lines
        assert_text_free(caplog.records, "AKIASECRETKEY0123", "s3.internal.example", "arn:aws")

    @pytest.mark.asyncio
    async def test_a_bug_in_one_check_next_to_a_refusal_is_logged_with_its_frames_when_no_bucket_is_readable_unchosen(
        self, connector, caplog,
    ) -> None:
        connector.data_source.hidden = {DENIED[1], BUCKET}          # the account lists one refused bucket
        connector.data_source.add_bucket("flaky")
        self._raise_for(connector, {"flaky"}, exc=TypeError)

        with caplog.at_level(logging.DEBUG), pytest.raises(ConnectorInitError, match="AccessDenied"):
            await connector.test_connection_and_access()

        lines = [r for r in caplog.records if r.getMessage() == "connector.bucket_access_check_failed"]
        assert len(lines) == 1 and lines[0].levelno == logging.ERROR and "in listing" in (lines[0].exc_text or ""), lines
        assert_text_free(caplog.records, "AKIASECRETKEY0123", "s3.internal.example", "arn:aws")

    @pytest.mark.asyncio
    async def test_every_check_that_raised_is_logged_once_on_the_way_to_a_readable_bucket(self, connector, caplog) -> None:
        for name in ("r1", "r2"):
            connector.data_source.add_bucket(name)
        stores = connector.data_source.stores
        connector.data_source.stores = {name: stores[name] for name in ("r1", "r2", BUCKET)}
        self._raise_for(connector, {"r1", "r2"}, exc=KeyError)

        with caplog.at_level(logging.DEBUG):
            assert await connector.test_connection_and_access() is True

        lines = [r for r in caplog.records if r.getMessage() == "connector.bucket_access_check_failed"]
        assert sorted(r.bucket for r in lines) == ["r1", "r2"], [r.bucket for r in lines]

    @pytest.mark.asyncio
    async def test_one_folder_refused_and_another_raising_are_both_in_the_warning_and_the_log(self, connector, config, caplog) -> None:
        connector.data_source.add_bucket("a")
        config.set_folders(["docs/", "reports/"])
        await self._choose(connector, config, ["a", BUCKET])
        real = connector.data_source.list_objects_v2

        async def listing(**kwargs):  # noqa: ANN202
            if kwargs["Bucket"] == "a" and kwargs.get("Prefix") == "docs/":
                return Response(False, error="AccessDenied: Access Denied", status_code=403)
            if kwargs["Bucket"] == "a" and kwargs.get("Prefix") == "reports/":
                raise TypeError(LEAKY)
            return await real(**kwargs)

        connector.data_source.list_objects_v2 = listing

        with caplog.at_level(logging.DEBUG):
            assert await connector.test_connection_and_access() is True

        sent = notices(connector)
        assert len(sent) == 1 and "a (AccessDenied, CheckFailed)" in sent[0]["message"], sent
        assert "failed unexpectedly" in sent[0]["message"]
        assert [r.levelno for r in caplog.records if r.getMessage() == "connector.bucket_access_check_failed"] == [logging.ERROR]

    @pytest.mark.asyncio
    async def test_the_checks_that_raised_before_the_test_raised_are_logged_with_their_frames_and_none_twice(self, connector, caplog) -> None:
        """TypeError, refused, RuntimeError x3: the third RuntimeError stops the test; the TypeError and the first two are not lost."""
        for name in ("r1", "r3", "r4", "r5"):
            connector.data_source.add_bucket(name)
        stores = connector.data_source.stores
        order = ["r1", DENIED[0], "r3", "r4", "r5", BUCKET]
        connector.data_source.stores = {name: stores[name] for name in order}
        real = connector.data_source.list_objects_v2

        async def listing(**kwargs):  # noqa: ANN202
            if kwargs["Bucket"] == "r1":
                raise TypeError(LEAKY)
            if kwargs["Bucket"] in ("r3", "r4", "r5"):
                raise RuntimeError(LEAKY)
            return await real(**kwargs)

        connector.data_source.list_objects_v2 = listing

        with caplog.at_level(logging.DEBUG), pytest.raises(ConnectorInitError, match="could not check access .RuntimeError."):
            await connector.test_connection_and_access()

        lines = [r for r in caplog.records if r.getMessage() == "connector.bucket_access_check_failed"]
        assert sorted(r.bucket for r in lines) == ["r1", "r3", "r4"], [r.bucket for r in lines]
        bug = next(r for r in lines if r.bucket == "r1")
        assert bug.levelno == logging.ERROR and "in listing" in (bug.exc_text or "")
        assert_text_free(caplog.records, "AKIASECRETKEY0123", "s3.internal.example", "arn:aws")

    @pytest.mark.asyncio
    async def test_the_line_for_a_check_that_raised_comes_before_the_skipped_lines_it_explains(self, connector, config, caplog) -> None:
        connector.data_source.add_bucket("flaky")
        await self._choose(connector, config, [BUCKET, "flaky"])
        self._raise_for(connector, {"flaky"}, exc=TypeError)

        with caplog.at_level(logging.DEBUG):
            assert await connector.test_connection_and_access() is True

        events = [r.getMessage() for r in caplog.records if r.getMessage() in ("connector.bucket_access_check_failed", "connector.bucket_skipped")]
        assert events == ["connector.bucket_access_check_failed", "connector.bucket_skipped"], events

    @pytest.mark.asyncio
    async def test_without_a_choice_the_line_for_a_check_that_raised_comes_before_the_skipped_lines_it_explains(self, connector, caplog) -> None:
        connector.data_source.add_bucket("flaky")
        self._first(connector, "flaky")
        self._raise_for(connector, {"flaky"}, exc=TypeError)

        with caplog.at_level(logging.DEBUG):
            assert await connector.test_connection_and_access() is True

        events = [r.getMessage() for r in caplog.records if r.getMessage() in ("connector.bucket_access_check_failed", "connector.bucket_skipped")]
        assert events == ["connector.bucket_access_check_failed", "connector.bucket_skipped"], events

    @pytest.mark.asyncio
    async def test_a_folder_refused_and_another_raising_name_the_bucket_in_each_line_and_hint(self, connector, config, caplog) -> None:
        connector.data_source.add_bucket("a")
        config.set_folders(["docs/", "reports/"])
        await self._choose(connector, config, ["a", BUCKET])
        real = connector.data_source.list_objects_v2

        async def listing(**kwargs):  # noqa: ANN202
            if kwargs["Bucket"] == "a" and kwargs.get("Prefix") == "docs/":
                return Response(False, error="AccessDenied: Access Denied", status_code=403)
            if kwargs["Bucket"] == "a" and kwargs.get("Prefix") == "reports/":
                raise TypeError(LEAKY)
            return await real(**kwargs)

        connector.data_source.list_objects_v2 = listing

        with caplog.at_level(logging.DEBUG):
            assert await connector.test_connection_and_access() is True

        skipped = [r for r in caplog.records if r.getMessage() == "connector.bucket_skipped"]
        assert sorted((r.bucket, r.error_code) for r in skipped) == [("a", "AccessDenied"), ("a", "CheckFailed")], skipped
        failed = [r for r in caplog.records if r.getMessage() == "connector.bucket_access_check_failed"]
        assert [r.bucket for r in failed] == ["a"], "the line names the bucket, not its folder"
        assert "The check of a failed unexpectedly (see the connector log)" in notices(connector)[0]["message"]

    @pytest.mark.asyncio
    async def test_folders_of_one_bucket_refused_the_same_way_show_the_code_and_log_the_skip_once(self, connector, config, caplog) -> None:
        connector.data_source.add_bucket("a")
        config.set_folders(["docs/", "reports/"])
        await self._choose(connector, config, ["a", BUCKET])
        real = connector.data_source.list_objects_v2

        async def listing(**kwargs):  # noqa: ANN202
            if kwargs["Bucket"] == "a":
                return Response(False, error="SlowDown: slow", status_code=503)
            return await real(**kwargs)

        connector.data_source.list_objects_v2 = listing

        with caplog.at_level(logging.DEBUG):
            assert await connector.test_connection_and_access() is True

        message = notices(connector)[0]["message"]
        assert "a (SlowDown)." in message and "SlowDown, SlowDown" not in message, message
        assert "a could not be listed; the next sync tries again." in message and "The others" not in message, message
        assert len([r for r in caplog.records if r.getMessage() == "connector.bucket_skipped"]) == 1

    @pytest.mark.asyncio
    async def test_one_folder_refused_and_another_raising_in_the_only_bucket_fail_with_the_refusal(self, connector, config) -> None:
        connector.data_source.add_bucket("a")
        config.set_folders(["docs/", "reports/"])
        await self._choose(connector, config, ["a"])

        async def listing(**kwargs):  # noqa: ANN202
            if kwargs.get("Prefix") == "reports/":
                return Response(False, error="AccessDenied: Access Denied", status_code=403)
            raise TypeError(LEAKY)          # the raising folder comes first

        connector.data_source.list_objects_v2 = listing

        with pytest.raises(ConnectorInitError) as refused:
            await connector.test_connection_and_access()
        assert "could not check access" not in str(refused.value), "the refusal is the answer, not the raise beside it"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("chosen", [True, False])
    async def test_when_every_check_raised_the_others_are_logged_and_the_one_that_propagates_only_by_the_connection_test(
        self, connector, config, caplog, chosen,
    ) -> None:
        for name in ("f1", "f2"):
            connector.data_source.add_bucket(name)
        if chosen:
            await self._choose(connector, config, ["f1", "f2"])
        else:
            connector.data_source.stores = {name: connector.data_source.stores[name] for name in ("f1", "f2")}

        async def listing(**kwargs):  # noqa: ANN202
            raise {"f1": TypeError, "f2": KeyError}[kwargs["Bucket"]](LEAKY)

        connector.data_source.list_objects_v2 = listing

        with caplog.at_level(logging.DEBUG), pytest.raises(ConnectorInitError, match="could not check access .TypeError."):
            await connector.test_connection_and_access()

        names = [r.getMessage() for r in caplog.records if r.getMessage().startswith("connector.") and "failed" in r.getMessage()]
        lines = [r for r in caplog.records if r.getMessage() == "connector.bucket_access_check_failed"]
        assert [r.bucket for r in lines] == ["f2"], "the bucket whose exception does not propagate is logged, the propagating one is not"
        assert lines[0].levelno == logging.ERROR and "in listing" in (lines[0].exc_text or "")
        assert names == ["connector.bucket_access_check_failed", "connector.connection_test_failed"], names
        assert_text_free(caplog.records, "AKIASECRETKEY0123", "s3.internal.example", "arn:aws")

    @pytest.mark.asyncio
    async def test_each_hint_names_exactly_the_buckets_of_its_own_cause(self, connector, config) -> None:
        """deny: refused; slow: throttled; gone: missing; boom: check raised; mixA: refused and missing; mixB: refused and throttled."""
        answers = {
            "deny": {"docs/": 403, "reports/": 403}, "slow": {"docs/": 503, "reports/": 503}, "gone": {"docs/": 404, "reports/": 404},
            "mixA": {"docs/": 403, "reports/": 404}, "mixB": {"docs/": 403, "reports/": 503},
        }
        for name in [*answers, "boom"]:
            connector.data_source.add_bucket(name)
        config.set_folders(["docs/", "reports/"])
        await self._choose(connector, config, [BUCKET, *answers, "boom"])
        real = connector.data_source.list_objects_v2
        texts = {403: "AccessDenied: Access Denied", 503: "SlowDown: slow", 404: "NoSuchBucket: gone"}

        async def listing(**kwargs):  # noqa: ANN202
            if kwargs["Bucket"] == "boom":
                raise TypeError(LEAKY)
            status = answers.get(kwargs["Bucket"], {}).get(kwargs.get("Prefix"))
            if status:
                return Response(False, error=texts[status], status_code=status)
            return await real(**kwargs)

        connector.data_source.list_objects_v2 = listing

        assert await connector.test_connection_and_access() is True

        message = notices(connector)[0]["message"]
        sentences = message.split(". ")      # a sentence is a hint only whole: a longer list of names must not pass for it
        assert "Check the name of the missing one(s) (gone, mixA)" in sentences, sentences
        assert "mixB, slow could not be listed; the next sync tries again" in sentences, sentences
        assert any(x.startswith("The check of boom failed unexpectedly (see the connector log)") for x in sentences), sentences
        assert connector.access_grant_hint in message

    @pytest.mark.asyncio
    async def test_a_second_connection_test_on_one_connector_logs_only_its_own_raised_checks(self, connector, config, caplog) -> None:
        connector.data_source.add_bucket("flaky")
        await self._choose(connector, config, [BUCKET, "flaky"])
        real = connector.data_source.list_objects_v2
        self._raise_for(connector, {"flaky"})

        with caplog.at_level(logging.DEBUG):
            assert await connector.test_connection_and_access() is True
            connector.data_source.list_objects_v2 = real                  # the bucket is healthy for the second test
            assert await connector.test_connection_and_access() is True

        lines = [r for r in caplog.records if r.getMessage() == "connector.bucket_access_check_failed"]
        assert len(lines) == 1, [(r.bucket, r.levelname) for r in lines]

    @pytest.mark.asyncio
    async def test_two_access_tests_at_once_on_one_connector_each_log_their_own_raised_check(self, connector, config, caplog) -> None:
        connector.data_source.add_bucket("flaky")
        await self._choose(connector, config, [DENIED[0], "flaky"])      # nothing readable: the way out is a returned problem
        real = connector.data_source.list_objects_v2
        raises = iter([TypeError, KeyError])      # each test's own check raises its own class

        async def listing(**kwargs):  # noqa: ANN202
            await asyncio.sleep(0)          # the two tests really interleave
            if kwargs["Bucket"] == "flaky":
                raise next(raises)(LEAKY)
            return await real(**kwargs)      # the refused bucket answers 403

        connector.data_source.list_objects_v2 = listing

        with caplog.at_level(logging.DEBUG):
            first, second = await asyncio.gather(connector._access_problem(), connector._access_problem())

        assert first is not None and second is not None
        lines = [r for r in caplog.records if r.getMessage() == "connector.bucket_access_check_failed"]
        assert len(lines) == 2, [(r.bucket, r.levelname) for r in lines]
        assert sorted(r.exc_text.rstrip().rsplit("\n", 1)[-1].split(":")[0] for r in lines) == ["KeyError", "TypeError"]

    @pytest.mark.asyncio
    async def test_when_every_folder_of_the_only_chosen_bucket_raises_the_check_raises(self, connector, config) -> None:
        connector.data_source.add_bucket("flaky")
        config.set_folders(["docs/", "reports/"])
        await self._choose(connector, config, ["flaky"])
        probed = self._raise_for(connector, {"flaky"})

        with pytest.raises(ConnectorInitError, match="could not check access .RuntimeError."):
            await connector.test_connection_and_access()
        assert probed == ["flaky", "flaky"], probed

    @pytest.mark.asyncio
    async def test_one_folder_that_raises_next_to_a_readable_one_warns_and_passes(self, connector, config) -> None:
        config.set_folders(["docs/", "reports/"])
        await self._choose(connector, config, [BUCKET])
        real = connector.data_source.list_objects_v2

        async def listing(**kwargs):  # noqa: ANN202
            if kwargs.get("Prefix") == "reports/":
                raise RuntimeError(LEAKY)
            return await real(**kwargs)

        connector.data_source.list_objects_v2 = listing

        assert await connector.test_connection_and_access() is True
        sent = notices(connector)
        assert len(sent) == 1 and "reports/" in sent[0]["message"], sent


@pytest.mark.asyncio
async def test_a_failed_access_check_raises_with_the_reason() -> None:
    from app.connectors.core.base.connector.connector_service import ConnectorInitError

    connector = make_connector("s3", FakeObjectStore(), FakeRecordsDb(), FakeCheckpointStore(), FakeConfigService())
    connector.notify = AsyncMock()
    connector.data_source.list_objects_v2 = AsyncMock(side_effect=ConnectionError("connection reset"))

    with pytest.raises(ConnectorInitError, match="ConnectionError"):
        await connector.test_connection_and_access()


@pytest.mark.asyncio
async def test_listing_logs_carry_the_status_and_the_vendor_reason(caplog) -> None:
    store = FakeObjectStore()
    connector = make_connector("s3", store, FakeRecordsDb(), FakeCheckpointStore(), FakeConfigService())
    connector.notify = AsyncMock()
    connector.data_source.list_objects_v2 = AsyncMock(
        return_value=Response(False, error="SlowDown: Please reduce your request rate.", status_code=503)
    )

    await sync_fails(connector.run_sync)

    line = logged_line(caplog.records, logging.WARNING, "connector.bucket_list_failed")
    assert (line.status, line.error_code) == (503, "SlowDown")
    assert_text_free(caplog.records, "Please reduce your request rate")


class TestStaleListingPosition:
    @pytest.mark.asyncio
    async def test_a_refused_saved_token_relists_the_bucket_and_says_so(self, connector, store, db, checkpoints) -> None:
        """AWS answers 400 InvalidArgument for a continuation token it no longer takes; that must not fail every run."""
        connector.data_source.denied.clear()
        for key in ("a.txt", "b.txt", "c.txt"):
            store.put(key)
        await connector.run_sync()
        store.delete("a.txt")
        for key, point in checkpoints.sync_points.items():
            if key.endswith(f"/{BUCKET}"):
                point["continuation_token"] = "stale"
        listing = connector.data_source.list_objects_v2

        async def refuses_stale(**kwargs: object) -> Response:
            if kwargs.get("ContinuationToken") == "stale":
                return Response(False, error="InvalidArgument: The continuation token provided is incorrect", status_code=400)
            return await listing(**kwargs)

        connector.data_source.list_objects_v2 = refuses_stale
        connector.notify.reset_mock()

        await connector.run_sync()

        assert db.paths() >= {f"{BUCKET}/b.txt", f"{BUCKET}/c.txt"}
        # Listed in full again, so the removal pass ran.
        assert f"{BUCKET}/a.txt" not in db.paths()
        assert all(p.get("continuation_token") is None for p in checkpoints.sync_points.values())
        assert [n["title"].split(": ", 1)[1] for n in notices(connector)] == ["Bucket listed again from the start"]


    @pytest.mark.asyncio
    async def test_a_position_refused_again_after_the_restart_is_a_listing_failure(
        self, connector, store, db, checkpoints,
    ) -> None:
        """One restart per listing: a store that refuses every token must not be re-listed for ever."""
        connector.data_source.denied.clear()
        for key in ("a.txt", "b.txt", "c.txt"):
            store.put(key)
        await connector.run_sync()
        for key, point in checkpoints.sync_points.items():
            if key.endswith(f"/{BUCKET}"):
                point["continuation_token"] = "stale"
        listing = connector.data_source.list_objects_v2
        calls = []

        async def refuses_every_token(**kwargs: object) -> Response:
            calls.append(kwargs.get("ContinuationToken"))
            if kwargs.get("Bucket") == BUCKET and kwargs.get("ContinuationToken"):
                return Response(False, error="InvalidArgument: The continuation token provided is incorrect", status_code=400)
            return await listing(**kwargs)

        connector.data_source.list_objects_v2 = refuses_every_token
        connector.notify.reset_mock()

        await connector.run_sync()

        assert [n["title"].split(": ", 1)[1] for n in notices(connector)] == [
            "Bucket listed again from the start", "Some buckets could not be listed",
        ]
        assert len(calls) < 10
        # Not listed to the end, so nothing is removed and the cleanup waits.
        assert db.deleted == [] and not connector.full_sync_coverage().complete
