"""GCS: a bucket the service account cannot read is skipped and reported; the other buckets still sync.

The data source is the real ``GCSDataSource`` over a fake storage client that raises the
``google.api_core`` exceptions the real client raises (Forbidden, NotFound, Unauthorized),
so the status codes travel the same path as in production.
"""

import logging
from collections.abc import Iterator
from unittest.mock import AsyncMock, MagicMock

import pytest
import requests
from google.api_core.exceptions import (
    Forbidden,
    NotFound,
    RetryError,
    ServiceUnavailable,
    TooManyRequests,
    Unauthorized,
)
from object_store_behaviour_fakes import (
    BUCKET,
    FakeCheckpointStore,
    FakeConfigService,
    FakeObjectStore,
    FakeRecordsDb,
    StoredObject,
    make_connector,
)

from app.connectors.core.base.connector.connector_service import BaseConnector
from app.connectors.core.registry.filters import Filter, FilterCollection, FilterType
from app.connectors.sources.google_cloud_storage.connector import GCSConnector
from app.services.notification.types import NotificationSeverity, NotificationType
from app.sources.external.gcs.gcs import GCSDataSource
from app.utils.api_call import ApiCallError
from tests.support.log_capture import assert_text_free

OTHER = "bucket-2"
THIRD = "bucket-3"
PROJECT = "secret-project-4242"
ACCOUNT = "sync-account@secret-project-4242.iam.gserviceaccount.com"
RAW = f"GET https://storage.googleapis.com/storage/v1/b/x/o?project={PROJECT}: {ACCOUNT} does not have storage.objects.list access"


class _Blob:
    def __init__(self, o: StoredObject) -> None:
        self.name, self.size, self.updated, self.time_created = o.key, len(o.body), o.modified, o.created
        self.etag, self.content_type, self.storage_class = "etag", "text/plain", "STANDARD"
        self.md5_hash, self.crc32c, self.generation, self.metageneration, self.metadata = "md5" + o.key, "c", 1, 1, None


class _Bucket:
    def __init__(self, name: str) -> None:
        self.name, self.id, self.location, self.location_type = name, name, "US", "multi-region"
        self.storage_class, self.time_created, self.updated, self.project_number = "STANDARD", None, None, 1


class _Listing:
    """What ``client.list_blobs`` returns: the error shows when the first page is read."""

    def __init__(self, blobs: list[_Blob], error: Exception | None, token: str | None) -> None:
        self._blobs, self._error, self.next_page_token, self.prefixes = blobs, error, token, set()

    @property
    def pages(self) -> Iterator[list[_Blob]]:
        if self._error:
            raise self._error
        yield self._blobs


class FakeStorageClient:
    """``google.cloud.storage.Client`` over fake stores; ``failures`` maps a bucket to the exception its listing raises."""

    def __init__(self, stores: dict[str, FakeObjectStore]) -> None:
        self.stores = stores
        self.failures: dict[str, Exception] = {}
        self.folder_failures: dict[tuple[str, str], Exception] = {}
        self.list_buckets_error: Exception | None = None
        self.list_buckets_result: list[str] = []
        self.get_bucket_error: Exception | None = None
        self.probed: list[str] = []

    def bucket(self, name: str) -> MagicMock:
        return MagicMock()

    def list_blobs(self, bucket: str, max_results: int | None = None, page_token: str | None = None, prefix: str | None = None, **_: object) -> _Listing:
        self.probed.append(bucket)
        if bucket in self.failures:
            return _Listing([], self.failures[bucket], None)
        for (name, folder), error in self.folder_failures.items():
            if name == bucket and (prefix or "").startswith(folder):
                return _Listing([], error, None)
        start = int(page_token) if page_token else 0
        objects, following = self.stores[bucket].page(prefix, start, max_results or 1000)
        return _Listing([_Blob(o) for o in objects], None, str(following) if following is not None else None)

    def list_buckets(self) -> list[_Bucket]:
        if self.list_buckets_error:
            raise self.list_buckets_error
        return [_Bucket(n) for n in self.list_buckets_result]

    def get_bucket(self, name: str) -> MagicMock:
        if self.get_bucket_error:
            raise self.get_bucket_error
        return MagicMock()


def choose_buckets(connector: GCSConnector, config: FakeConfigService, names: list[str]) -> None:
    """The Bucket Names filter, as the config store holds it and as ``init`` loaded it."""
    config.sync_filters["buckets"] = {"operator": "in", "value": names, "type": "multiselect"}
    connector.sync_filters = FilterCollection(
        filters=[Filter(key="buckets", value=names, type=FilterType.MULTISELECT, operator="in")]
    )


def forbidden() -> Forbidden:
    return Forbidden(RAW)


def missing() -> NotFound:
    return NotFound(RAW)


@pytest.fixture
def storage(store: FakeObjectStore) -> FakeStorageClient:
    return FakeStorageClient({BUCKET: store, OTHER: FakeObjectStore(), THIRD: FakeObjectStore()})


@pytest.fixture
def connector(
    storage: FakeStorageClient, store: FakeObjectStore, db: FakeRecordsDb, checkpoints: FakeCheckpointStore, config: FakeConfigService,
) -> GCSConnector:
    """Three named buckets, read through the real data source."""
    connector = make_connector("gcs", store, db, checkpoints, config)
    client = MagicMock()
    client.get_storage_client.return_value = storage
    connector.data_source = GCSDataSource(client)
    connector.bucket_name = None
    choose_buckets(connector, config, [BUCKET, OTHER, THIRD])
    connector.notify = AsyncMock()
    return connector


def notices(connector: BaseConnector) -> list[dict]:
    return [c.kwargs for c in connector.notify.await_args_list]


def skipped(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.getMessage() == "connector.bucket_skipped"]


class TestInit:
    @pytest.mark.asyncio
    async def test_one_refused_bucket_among_three_still_inits_and_warns_once(self, connector, storage) -> None:
        storage.failures[OTHER] = forbidden()
        storage.list_buckets_error = forbidden()

        assert await connector.test_connection_and_access() is True

        sent = notices(connector)
        assert len(sent) == 1
        assert sent[0]["severity"] == NotificationSeverity.WARNING
        assert f"{OTHER} (Forbidden)" in sent[0]["message"]

    @pytest.mark.asyncio
    async def test_every_named_bucket_refused_fails_init(self, connector, storage) -> None:
        for name in (BUCKET, OTHER, THIRD):
            storage.failures[name] = forbidden()

        assert await connector.test_connection_and_access() is False

    @pytest.mark.asyncio
    async def test_invalid_credentials_fail_init(self, connector, storage) -> None:
        for name in (BUCKET, OTHER, THIRD):
            storage.failures[name] = Unauthorized(RAW)

        assert await connector.test_connection_and_access() is False

    @pytest.mark.asyncio
    async def test_a_missing_bucket_gets_its_own_hint(self, connector, storage) -> None:
        storage.failures[OTHER] = missing()

        assert await connector.test_connection_and_access() is True

        message = notices(connector)[0]["message"]
        assert f"{OTHER} (NotFound)" in message
        assert "Check the name" in message

    @pytest.mark.asyncio
    async def test_the_configured_bucket_needs_no_permission_to_list_buckets(self, connector, storage) -> None:
        connector.bucket_name = BUCKET
        storage.list_buckets_error = forbidden()

        assert await connector.test_connection_and_access() is True

    @pytest.mark.asyncio
    async def test_no_notice_leaks_the_provider_text(self, connector, storage) -> None:
        storage.failures[OTHER] = forbidden()

        await connector.test_connection_and_access()

        text = str(notices(connector))
        assert PROJECT not in text and ACCOUNT not in text and "googleapis" not in text


class TestSync:
    @pytest.mark.asyncio
    async def test_a_refused_bucket_is_skipped_and_the_others_sync(self, connector, storage, store, db, caplog) -> None:
        store.put("a.txt")
        storage.stores[THIRD].put("c.txt")
        storage.failures[OTHER] = forbidden()
        caplog.set_level(logging.WARNING)

        await connector.run_sync()

        assert {f"{BUCKET}/a.txt", f"{THIRD}/c.txt"} <= db.paths()
        sent = notices(connector)
        assert len(sent) == 1
        assert f"{OTHER} (Forbidden)" in sent[0]["message"]
        [line] = skipped(caplog)
        assert (line.bucket, line.error_code, line.reason) == (OTHER, "Forbidden", "access_denied")
        assert connector.full_sync_coverage().complete is False

    @pytest.mark.asyncio
    async def test_the_notice_and_the_log_hold_no_provider_text(self, connector, storage, store, caplog) -> None:
        store.put("a.txt")
        storage.failures[OTHER] = forbidden()
        caplog.set_level(logging.DEBUG)

        await connector.run_sync()

        text = str(notices(connector))
        assert PROJECT not in text and ACCOUNT not in text and "googleapis" not in text
        # Every line, its fields and its stack, not only the skip lines.
        assert_text_free(caplog.records, PROJECT, ACCOUNT, "googleapis")

    @pytest.mark.asyncio
    async def test_a_missing_bucket_is_not_called_access_denied(self, connector, storage, store, caplog) -> None:
        store.put("a.txt")
        storage.failures[OTHER] = missing()
        caplog.set_level(logging.WARNING)

        await connector.run_sync()

        [line] = skipped(caplog)
        assert (line.reason, line.error_code) == ("not_found", "NotFound")
        sent = notices(connector)
        assert len(sent) == 1 and "not found" in sent[0]["title"].lower()

    @pytest.mark.asyncio
    async def test_one_notice_per_problem_kind(self, connector, storage, store) -> None:
        store.put("a.txt")
        storage.failures[OTHER] = forbidden()
        storage.failures[THIRD] = missing()

        await connector.run_sync()

        assert len(notices(connector)) == 2

    @pytest.mark.asyncio
    async def test_every_bucket_refused_fails_the_run_naming_them(self, connector, storage, store, db) -> None:
        store.put("a.txt")
        await connector.run_sync()
        storage.failures[BUCKET] = forbidden()
        storage.failures[OTHER] = forbidden()
        storage.failures[THIRD] = missing()

        with pytest.raises(RuntimeError, match=rf"sync failed.*{BUCKET} \(Forbidden\).*{THIRD} \(NotFound\)"):
            await connector.run_sync()

        assert f"{BUCKET}/a.txt" in db.paths()
        assert not db.deleted

    @pytest.mark.asyncio
    async def test_records_of_a_bucket_that_becomes_refused_are_kept(self, connector, storage, store, db) -> None:
        store.put("a.txt")
        storage.stores[THIRD].put("c.txt")
        await connector.run_sync()
        storage.failures[THIRD] = forbidden()

        await connector.run_sync()

        assert {f"{BUCKET}/a.txt", f"{THIRD}/c.txt"} <= db.paths()
        assert not db.deleted

    @pytest.mark.asyncio
    async def test_a_bucket_that_raises_mid_sync_lets_the_others_finish(self, connector, storage, store, db) -> None:
        store.put("a.txt")
        storage.stores[THIRD].put("c.txt")
        storage.failures[OTHER] = RuntimeError("boom " + PROJECT)

        await connector.run_sync()

        assert {f"{BUCKET}/a.txt", f"{THIRD}/c.txt"} <= db.paths()
        assert PROJECT not in str(notices(connector))

    @pytest.mark.asyncio
    async def test_listing_every_bucket_refused_fails_the_run(self, connector, storage, config) -> None:
        del config.sync_filters["buckets"]
        connector.sync_filters = FilterCollection()
        storage.list_buckets_error = forbidden()

        with pytest.raises(ConnectionError, match="Forbidden"):
            await connector.run_sync()

        assert len(notices(connector)) == 1
        assert PROJECT not in str(notices(connector))

    @pytest.mark.asyncio
    async def test_the_incremental_sync_reports_the_same_way(self, connector, storage, store, db) -> None:
        store.put("a.txt")
        storage.failures[OTHER] = forbidden()

        await connector.run_incremental_sync()

        assert f"{BUCKET}/a.txt" in db.paths()
        assert len(notices(connector)) == 1

        storage.failures[BUCKET] = forbidden()
        storage.failures[THIRD] = forbidden()
        with pytest.raises(RuntimeError, match="sync failed"):
            await connector.run_incremental_sync()


class TestIncrementalListBuckets:
    @pytest.mark.asyncio
    async def test_a_refused_bucket_list_fails_the_incremental_sync_and_keeps_records(self, connector, storage, store, db, config) -> None:
        store.put("a.txt")
        await connector.run_sync()
        del config.sync_filters["buckets"]
        connector.sync_filters = FilterCollection()
        storage.list_buckets_error = forbidden()

        with pytest.raises(ConnectionError, match="Forbidden"):
            await connector.run_incremental_sync()

        sent = notices(connector)
        assert len(sent) == 1 and "(Forbidden)" in sent[0]["message"]
        assert PROJECT not in str(sent) and ACCOUNT not in str(sent)
        assert f"{BUCKET}/a.txt" in db.paths() and not db.deleted


def unnamed(connector: GCSConnector, config: FakeConfigService) -> GCSConnector:
    """No bucket chosen: every bucket the account lists is a candidate."""
    del config.sync_filters["buckets"]
    connector.sync_filters = FilterCollection()
    return connector


class TestInitWithoutNamedBuckets:
    @pytest.fixture
    def listing(self, connector, storage, config) -> FakeStorageClient:
        unnamed(connector, config)
        storage.list_buckets_result = [BUCKET, OTHER, THIRD]
        return storage

    @pytest.mark.asyncio
    async def test_a_refused_bucket_next_to_a_readable_one_warns(self, connector, listing) -> None:
        listing.failures[BUCKET] = forbidden()

        assert await connector.test_connection_and_access() is True

        sent = notices(connector)
        assert len(sent) == 1 and f"{BUCKET} (Forbidden)" in sent[0]["message"]

    @pytest.mark.asyncio
    async def test_every_listed_bucket_refused_fails_with_a_notice(self, connector, listing) -> None:
        for name in (BUCKET, OTHER, THIRD):
            listing.failures[name] = forbidden()

        assert await connector.test_connection_and_access() is False

        sent = notices(connector)
        assert len(sent) == 1 and "(Forbidden)" in sent[0]["message"]
        assert PROJECT not in str(sent) and ACCOUNT not in str(sent)

    @pytest.mark.asyncio
    async def test_a_refused_bucket_list_fails_with_a_notice_and_no_provider_text(self, connector, listing) -> None:
        listing.list_buckets_error = forbidden()

        assert await connector.test_connection_and_access() is False

        sent = notices(connector)
        assert len(sent) == 1 and "(Forbidden)" in sent[0]["message"]
        assert PROJECT not in str(sent) and ACCOUNT not in str(sent)


class TestTransientErrorsAtInit:
    @pytest.mark.asyncio
    async def test_a_503_is_not_called_an_access_problem(self, connector, storage, caplog) -> None:
        storage.failures[OTHER] = ServiceUnavailable(RAW)
        caplog.set_level(logging.WARNING)

        assert await connector.test_connection_and_access() is True

        [line] = skipped(caplog)
        assert line.reason == "not_listed"
        message = notices(connector)[0]["message"]
        assert f"{OTHER} (HTTP503)" in message
        assert "storage.objects" not in message and "try again" in message

    @pytest.mark.asyncio
    async def test_a_missing_bucket_is_logged_as_not_found(self, connector, storage, caplog) -> None:
        storage.failures[OTHER] = missing()
        caplog.set_level(logging.WARNING)

        await connector.test_connection_and_access()

        [line] = skipped(caplog)
        assert (line.reason, line.error_code) == ("not_found", "NotFound")

    @pytest.mark.asyncio
    async def test_a_refusal_is_logged_as_access_denied_at_warning(self, connector, storage, caplog) -> None:
        storage.failures[OTHER] = forbidden()
        caplog.set_level(logging.WARNING)

        await connector.test_connection_and_access()

        [line] = skipped(caplog)
        assert (line.reason, line.levelno) == ("access_denied", logging.WARNING)


class TestRefusedFolders:
    @pytest.fixture
    def folders(self, connector, storage, store, config) -> FakeStorageClient:
        connector.bucket_name = BUCKET
        del config.sync_filters["buckets"]
        connector.sync_filters = FilterCollection()
        config.set_folders(["a", "b"])
        store.put("a/x.txt")
        store.put("b/y.txt")
        storage.folder_failures[(BUCKET, "b/")] = forbidden()
        return storage

    @pytest.mark.asyncio
    async def test_a_refused_folder_does_not_fail_the_run_or_the_bucket(self, connector, folders, db, caplog) -> None:
        caplog.set_level(logging.WARNING)

        await connector.run_sync()

        assert f"{BUCKET}/a/x.txt" in db.paths()
        [line] = skipped(caplog)
        assert (line.bucket, line.error_code) == (f"{BUCKET}/b/", "Forbidden")
        sent = notices(connector)
        assert len(sent) == 1 and "folders" in sent[0]["title"].lower()
        assert f"{BUCKET}/b/ (Forbidden)" in sent[0]["message"]
        assert connector.full_sync_coverage().complete is False

    @pytest.mark.asyncio
    async def test_every_folder_refused_fails_the_run(self, connector, folders) -> None:
        folders.folder_failures[(BUCKET, "a/")] = forbidden()

        with pytest.raises(RuntimeError, match=rf"{BUCKET} \(Forbidden\)"):
            await connector.run_sync()


class TestRunFailureMessage:
    @pytest.mark.asyncio
    async def test_the_message_counts_the_buckets_it_does_not_name(self, connector, storage, config) -> None:
        names = [f"many-{i:02d}" for i in range(13)]
        for name in names:
            storage.stores[name] = FakeObjectStore()
            storage.failures[name] = forbidden()
        choose_buckets(connector, config, names)

        with pytest.raises(RuntimeError, match=r"and 3 more"):
            await connector.run_sync()


class TestStatusCodeOfTheDataSource:
    """The real data source puts the HTTP status on a failed response; the connector's code does not depend on the message."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("error", "status"), [(forbidden(), 403), (Unauthorized(RAW), 401), (ServiceUnavailable(RAW), 503)])
    async def test_a_failed_listing_carries_the_status(self, connector, storage, error, status) -> None:
        storage.failures[OTHER] = error

        response = await connector.data_source.list_blobs(bucket_name=OTHER, max_results=1)

        assert (response.success, response.status_code) == (False, status)

    @pytest.mark.asyncio
    async def test_a_missing_bucket_carries_404(self, connector, storage) -> None:
        storage.failures[OTHER] = missing()

        response = await connector.data_source.list_blobs(bucket_name=OTHER, max_results=1)

        assert response.status_code == 404

    @pytest.mark.asyncio
    async def test_a_failed_bucket_list_carries_the_status(self, connector, storage) -> None:
        storage.list_buckets_error = forbidden()

        response = await connector.data_source.list_buckets()

        assert response.status_code == 403

    @pytest.mark.asyncio
    async def test_a_failed_bucket_lookup_carries_the_status(self, connector, storage) -> None:
        storage.get_bucket_error = forbidden()

        response = await connector.data_source.get_bucket_properties(OTHER)

        assert response.status_code == 403

    def test_the_status_decides_even_when_the_message_names_another_code(self) -> None:
        from app.connectors.sources.google_cloud_storage.connector import (
            _gcs_error_code,
        )

        response = MagicMock(status_code=403, error="GCS API error: 404 not what the status says")

        assert _gcs_error_code(response) == "Forbidden"
        assert _gcs_error_code(MagicMock(status_code=None, error="Bucket not found: x")) == "NotFound"
        assert _gcs_error_code(MagicMock(status_code=None, error="Unexpected error: boom")) == "Error"


class TestARecoveredBucketIsNotRemembered:
    """The problems of one run are not carried into the next."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("error", "code"), [
        (ServiceUnavailable(RAW), "HTTP503"),
        (TooManyRequests(RAW), "HTTP429"),
        (RetryError("Timeout of 120.0s exceeded, last exception: 503 " + RAW, cause=None), "Error"),
        (requests.exceptions.ReadTimeout(RAW), "Error"),
    ])
    async def test_a_transient_failure_skips_the_bucket_then_the_next_run_is_clean(
        self, connector, storage, store, db, caplog, error, code,
    ) -> None:
        store.put("a.txt")
        storage.stores[OTHER].put("b.txt")
        await connector.run_sync()
        connector.notify.reset_mock()
        caplog.set_level(logging.WARNING)

        storage.failures[OTHER] = error
        await connector.run_sync()

        assert f"{OTHER}/b.txt" in db.paths() and not db.deleted
        [line] = skipped(caplog)
        assert (line.bucket, line.reason, line.error_code) == (OTHER, "not_listed", code)
        sent = notices(connector)
        assert len(sent) == 1 and f"{OTHER} ({code})" in sent[0]["message"]
        assert connector.full_sync_coverage().complete is False

        del storage.failures[OTHER]
        connector.notify.reset_mock()
        caplog.clear()
        await connector.run_sync()

        assert notices(connector) == [] and skipped(caplog) == []
        assert connector.full_sync_coverage().complete is True

    @pytest.mark.asyncio
    async def test_a_refused_folder_is_not_remembered_by_the_next_run(self, connector, storage, store, config, caplog) -> None:
        connector.bucket_name = BUCKET
        del config.sync_filters["buckets"]
        connector.sync_filters = FilterCollection()
        config.set_folders(["a", "c"])
        store.put("a/x.txt")
        store.put("c/z.txt")
        storage.folder_failures[(BUCKET, "a/")] = ServiceUnavailable(RAW)
        await connector.run_sync()
        assert notices(connector)
        storage.folder_failures.clear()
        connector.notify.reset_mock()
        caplog.set_level(logging.WARNING)
        caplog.clear()

        await connector.run_sync()

        assert notices(connector) == [] and skipped(caplog) == []
        assert connector.full_sync_coverage().complete is True


class TestUnauthorizedAndTheErrorCode:
    @pytest.mark.asyncio
    async def test_unauthorized_during_sync_is_access_denied(self, connector, storage, store, caplog) -> None:
        store.put("a.txt")
        storage.failures[OTHER] = Unauthorized(RAW)
        caplog.set_level(logging.WARNING)

        await connector.run_sync()

        [line] = skipped(caplog)
        assert (line.reason, line.error_code) == ("access_denied", "Unauthorized")

    @pytest.mark.parametrize(("status", "error", "code"), [
        (403, "x", "Forbidden"), (401, "x", "Unauthorized"), (404, "x", "NotFound"), (503, "x", "HTTP503"),
        (None, "GCS API error: 403 GET https://x", "Forbidden"), (None, "Bucket not found: b", "NotFound"),
        (None, "Unexpected error: 403 boom", "Error"),
        (None, "GCS API error: Timeout of 120s exceeded, last exception: 503", "Error"),
        (None, None, "Error"), ("403", "x", "Error"),
    ])
    def test_the_error_code_table(self, status, error, code) -> None:
        from app.connectors.sources.google_cloud_storage.connector import (
            _gcs_error_code,
        )

        assert _gcs_error_code(MagicMock(status_code=status, error=error)) == code


class TestInitHintsByCause:
    @pytest.mark.asyncio
    async def test_a_mixed_refusal_and_503_gets_both_hints_and_each_reason(self, connector, storage, caplog) -> None:
        storage.failures[OTHER] = ServiceUnavailable(RAW)
        storage.failures[THIRD] = forbidden()
        caplog.set_level(logging.WARNING)

        assert await connector.test_connection_and_access() is True

        [sent] = notices(connector)
        assert {(r.bucket, r.reason) for r in skipped(caplog)} == {(OTHER, "not_listed"), (THIRD, "access_denied")}
        assert "try again" in sent["message"] and "storage.objects.list" in sent["message"]

    @pytest.mark.asyncio
    async def test_every_bucket_503_is_a_sync_error_with_no_permission_hint(self, connector, storage) -> None:
        for name in (BUCKET, OTHER, THIRD):
            storage.failures[name] = ServiceUnavailable(RAW)

        # An outage, not a credential problem: the status reaches the caller instead of False.
        with pytest.raises(ApiCallError) as raised:
            await connector.test_connection_and_access()
        assert raised.value.status_code == 503

        [sent] = notices(connector)
        assert sent["type"] == NotificationType.CONNECTOR_SYNC_ERROR
        assert "storage.objects.list" not in sent["message"]


class TestInitWithAccessToChosenFoldersOnly:
    @pytest.fixture
    def folder_only(self, connector, storage, store, config) -> FakeStorageClient:
        """The bucket root is refused; only listings under a/ are allowed (managed-folder access)."""
        connector.bucket_name = BUCKET
        del config.sync_filters["buckets"]
        connector.sync_filters = FilterCollection()
        config.set_folders(["a"])
        connector.sync_filters = FilterCollection(
            filters=[Filter(key="folder_paths", value=["a"], type=FilterType.LIST, operator="in")]
        )
        store.put("a/x.txt")
        allowed = storage.list_blobs

        def list_blobs(bucket, max_results=None, page_token=None, prefix=None, **kw) -> _Listing:
            if not (prefix or "").startswith("a/"):
                return _Listing([], forbidden(), None)
            return allowed(bucket, max_results=max_results, page_token=page_token, prefix=prefix, **kw)

        storage.list_blobs = list_blobs
        return storage

    @pytest.mark.asyncio
    async def test_init_passes_when_every_chosen_folder_is_readable(self, connector, folder_only) -> None:
        assert await connector.test_connection_and_access() is True
        assert notices(connector) == []

    @pytest.mark.asyncio
    async def test_init_fails_when_no_chosen_folder_is_readable(self, connector, folder_only) -> None:
        folder_only.folder_failures[(BUCKET, "a/")] = forbidden()

        assert await connector.test_connection_and_access() is False

    @pytest.mark.asyncio
    async def test_one_readable_folder_among_several_is_enough_for_init(self, connector, folder_only) -> None:
        connector.sync_filters = FilterCollection(
            filters=[Filter(key="folder_paths", value=["a", "b"], type=FilterType.LIST, operator="in")]
        )

        assert await connector.test_connection_and_access() is True
        assert notices(connector) == []


class TestReviewRoundOne:
    """Every listed bucket is probed, only the sync's buckets count, 401 is not an IAM grant, outages stay outages."""

    @pytest.fixture
    def listing(self, connector, storage, config) -> FakeStorageClient:
        unnamed(connector, config)
        storage.list_buckets_result = [BUCKET, OTHER, THIRD]
        return storage

    @pytest.mark.asyncio
    async def test_a_refused_bucket_listed_after_a_readable_one_is_named(self, connector, listing) -> None:
        listing.failures[OTHER] = forbidden()

        assert await connector.test_connection_and_access() is True

        [sent] = notices(connector)
        assert f"{OTHER} (Forbidden)" in sent["message"] and sent["severity"] == NotificationSeverity.WARNING

    @pytest.mark.asyncio
    async def test_a_bucket_the_filter_excludes_does_not_make_init_pass(self, connector, listing, config) -> None:
        connector.sync_filters = FilterCollection(
            filters=[Filter(key="buckets", value=[BUCKET, OTHER], type=FilterType.MULTISELECT, operator="not_in")]
        )
        listing.failures[THIRD] = forbidden()

        assert await connector.test_connection_and_access() is False

        assert set(listing.probed) == {THIRD}

    @pytest.mark.asyncio
    async def test_unauthorized_at_init_is_not_told_to_grant_iam(self, connector, storage) -> None:
        storage.failures[OTHER] = Unauthorized(RAW)

        assert await connector.test_connection_and_access() is True

        [sent] = notices(connector)
        assert f"{OTHER} (Unauthorized)" in sent["message"]
        assert "storage.objects.list" not in sent["message"] and "rejected" in sent["message"]

    @pytest.mark.asyncio
    async def test_unauthorized_in_a_sync_is_not_told_to_grant_iam(self, connector, storage, store) -> None:
        store.put("a.txt")
        storage.failures[OTHER] = Unauthorized(RAW)
        storage.failures[THIRD] = forbidden()

        await connector.run_sync()

        [sent] = [n for n in notices(connector) if "cannot read" in n["message"]]
        assert "rejected" in sent["message"] and "storage.objects.list" in sent["message"]
        connector.notify.reset_mock()
        storage.failures.pop(THIRD)

        await connector.run_sync()

        [sent] = [n for n in notices(connector) if "cannot read" in n["message"]]
        assert "storage.objects.list" not in sent["message"] and "rejected" in sent["message"]

    @pytest.mark.asyncio
    async def test_a_listed_bucket_set_that_only_answers_503_is_an_outage(self, connector, listing) -> None:
        for name in (BUCKET, OTHER, THIRD):
            listing.failures[name] = ServiceUnavailable(RAW)

        with pytest.raises(ApiCallError) as raised:
            await connector.test_connection_and_access()
        assert raised.value.status_code == 503

    @pytest.mark.asyncio
    async def test_a_bucket_list_that_answers_429_is_an_outage(self, connector, listing) -> None:
        listing.list_buckets_error = TooManyRequests(RAW)

        with pytest.raises(ApiCallError) as raised:
            await connector.test_connection_and_access()
        assert raised.value.status_code == 429

    @pytest.mark.asyncio
    async def test_a_refusal_next_to_an_outage_is_still_false(self, connector, storage) -> None:
        storage.failures[BUCKET] = ServiceUnavailable(RAW)
        storage.failures[OTHER] = forbidden()
        storage.failures[THIRD] = forbidden()

        assert await connector.test_connection_and_access() is False

    @pytest.mark.asyncio
    async def test_the_probe_lists_off_the_event_loop_thread(self, connector, storage) -> None:
        import threading

        seen: list[int] = []
        real = storage.list_blobs

        def list_blobs(*args: object, **kwargs: object) -> _Listing:
            seen.append(threading.get_ident())
            return real(*args, **kwargs)

        storage.list_blobs = list_blobs

        assert await connector.test_connection_and_access() is True

        assert seen and threading.get_ident() not in seen

    @pytest.mark.asyncio
    async def test_a_bucket_sync_that_raises_logs_no_error_text(self, connector, storage, store, caplog) -> None:
        store.put("a.txt")
        failure = RuntimeError(f"write failed {RAW}")
        real = connector._sync_bucket

        async def sync_bucket(name: str) -> None:
            if name == OTHER:
                raise failure
            await real(name)

        connector._sync_bucket = sync_bucket
        caplog.set_level(logging.DEBUG)

        await connector.run_sync()
        await connector.run_incremental_sync()

        assert sum(r.getMessage() == "connector.bucket_sync_failed" for r in caplog.records) == 2
        assert_text_free(caplog.records, PROJECT, ACCOUNT, "googleapis")

    @pytest.mark.asyncio
    async def test_a_listing_that_raises_logs_no_error_text(self, connector, storage, store, caplog) -> None:
        store.put("a.txt")
        failure = RuntimeError(f"socket closed {RAW}")
        real = connector.data_source.list_blobs

        async def list_blobs(bucket_name: str, **kwargs: object) -> object:
            if bucket_name == OTHER:
                raise failure
            return await real(bucket_name=bucket_name, **kwargs)

        connector.data_source.list_blobs = list_blobs
        caplog.set_level(logging.DEBUG)

        await connector.run_sync()

        assert any(r.getMessage() == "connector.bucket_list_failed" for r in caplog.records)
        assert_text_free(caplog.records, PROJECT, ACCOUNT, "googleapis")

    @pytest.mark.asyncio
    async def test_a_connection_test_that_raises_logs_no_error_text(self, connector, caplog) -> None:
        failure = RuntimeError(f"connect failed {RAW}")
        connector.data_source.list_blobs = AsyncMock(side_effect=failure)
        caplog.set_level(logging.DEBUG)

        assert await connector.test_connection_and_access() is False

        assert any(r.getMessage() == "connector.connection_test_failed" for r in caplog.records)
        assert_text_free(caplog.records, PROJECT, ACCOUNT, "googleapis")
