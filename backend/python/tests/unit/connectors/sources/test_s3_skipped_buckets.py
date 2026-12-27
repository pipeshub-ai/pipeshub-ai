"""A bucket the key cannot read is skipped and reported; the other buckets still sync."""

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from botocore.exceptions import SSLError

from app.connectors.core.base.connector.connector_service import (
    ConnectorInitError,
    IncompleteSyncError,
)
from app.connectors.core.registry.filters import (
    Filter,
    FilterCollection,
    FilterType,
    ListOperator,
)
from app.connectors.sources.s3.base_connector import (
    _AccessProblem,
    _error_code,
    _reason,
    _scrubbed,
)
from app.services.notification.types import NotificationSeverity
from app.sources.external.cloudflare_r2.cloudflare_r2 import (
    _ssl_error_text as r2_ssl_error_text,
)
from app.sources.external.minio.minio import _unexpected_error_text as minio_error_text
from tests.support.log_capture import assert_text_free, failure_line, logged_line
from tests.unit.connectors.sources.test_s3_base_connector import (  # noqa: F401 - fixtures
    _make_response,
    mock_config_service,
    mock_data_entities_processor,
    mock_data_store_provider,
    mock_logger,
    s3_connector,
)

SECRET = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
DENIED = "AccessDenied: User arn:aws:iam::123456789012:user/x is not authorized (host s3.internal.example)"


def _select(connector, names) -> None:
    connector.sync_filters = FilterCollection(
        filters=[Filter(key="buckets", value=names, type=FilterType.MULTISELECT, operator="in")]
    )


def _source(denied=(), missing=(), list_buckets_ok=False) -> MagicMock:
    """list_objects_v2 answers per bucket: denied -> 403, missing -> NoSuchBucket, others empty."""
    source = MagicMock()
    source.list_buckets = AsyncMock(
        return_value=_make_response(True, data={"Buckets": []})
        if list_buckets_ok else _make_response(False, error=DENIED, status_code=403)
    )

    async def listing(Bucket, **_kwargs) -> MagicMock:
        if Bucket in denied:
            return _make_response(False, error=DENIED, status_code=403)
        if Bucket in missing:
            return _make_response(False, error="NoSuchBucket: gone", status_code=404)
        return _make_response(True, data={})

    source.list_objects_v2 = AsyncMock(side_effect=listing)
    source.head_object = AsyncMock(return_value=_make_response(True, data={}))
    return source


def test_error_code_keeps_only_the_code() -> None:
    assert _error_code(DENIED) == "AccessDenied"
    assert _error_code("NoSuchBucket") == "NoSuchBucket"
    assert _error_code("") == "Error"
    assert _error_code("403 Forbidden") == "Error"


class TestInit:
    @pytest.mark.asyncio
    async def test_list_buckets_denied_but_named_buckets_readable_inits(self, s3_connector) -> None:  # noqa: F811
        _select(s3_connector, ["a", "b"])
        s3_connector.data_source = _source()
        assert await s3_connector.test_connection_and_access() is True
        s3_connector.data_source.list_buckets.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_one_of_three_named_buckets_denied_inits_and_warns_once(self, s3_connector) -> None:  # noqa: F811
        _select(s3_connector, ["a", "b", "c"])
        s3_connector.data_source = _source(denied={"b"})
        s3_connector.notify = AsyncMock()
        assert await s3_connector.test_connection_and_access() is True
        s3_connector.notify.assert_awaited_once()
        kw = s3_connector.notify.await_args.kwargs
        assert kw["severity"] == NotificationSeverity.WARNING
        assert "b (AccessDenied)" in kw["message"]
        assert "arn:aws" not in kw["message"] and "internal.example" not in kw["message"]

    @pytest.mark.asyncio
    async def test_all_named_buckets_denied_fails_with_message(self, s3_connector) -> None:  # noqa: F811
        _select(s3_connector, ["a", "b"])
        s3_connector.data_source = _source(denied={"a", "b"})
        s3_connector.notify = AsyncMock()
        with pytest.raises(ConnectorInitError, match="bucket 'a'"):
            await s3_connector.test_connection_and_access()

    @pytest.mark.asyncio
    async def test_invalid_credentials_fail_init(self, s3_connector) -> None:  # noqa: F811
        _select(s3_connector, ["a"])
        source = _source()
        source.list_objects_v2 = AsyncMock(
            return_value=_make_response(False, error="InvalidAccessKeyId: unknown key", status_code=403)
        )
        s3_connector.data_source = source
        s3_connector.notify = AsyncMock()
        with pytest.raises(ConnectorInitError, match="InvalidAccessKeyId"):
            await s3_connector.test_connection_and_access()


def _prepare_run(connector, source, names, caplog=None) -> None:
    connector.data_source = source
    connector.notify = AsyncMock()
    connector.record_sync_point = MagicMock()
    connector.record_sync_point.read_sync_point = AsyncMock(return_value=None)
    connector.record_sync_point.update_sync_point = AsyncMock()
    connector._get_bucket_region = AsyncMock(return_value="us-east-1")
    connector._create_record_groups_for_buckets = AsyncMock()
    connector._start_run(full=True)
    _select(connector, names)


async def _run_buckets(connector, names) -> None:
    with patch("app.connectors.sources.s3.base_connector.recorded_ids", new=AsyncMock(return_value=set())), \
         patch("app.connectors.sources.s3.base_connector.remove_records_not_listed", new=AsyncMock()), \
         patch("app.connectors.sources.s3.base_connector.clean_up_scope", new=AsyncMock()), \
         patch("app.connectors.sources.s3.base_connector.remove_container", new=AsyncMock()):
        await connector._sync_buckets(names)
        await connector._report_bucket_problems(names, chosen=True)


class TestRunSkipsBuckets:
    @pytest.mark.asyncio
    async def test_denied_bucket_skipped_others_sync_one_notification(self, s3_connector, caplog) -> None:  # noqa: F811
        names = ["a", "b", "c"]
        _prepare_run(s3_connector, _source(denied={"b"}), names)
        with caplog.at_level(logging.WARNING):
            await _run_buckets(s3_connector, names)  # no raise: partial, not failed
        listed = {c.kwargs["Bucket"] for c in s3_connector.data_source.list_objects_v2.await_args_list}
        assert listed == {"a", "b", "c"}
        s3_connector._create_record_groups_for_buckets.assert_any_await(["a"], {})
        s3_connector._create_record_groups_for_buckets.assert_any_await(["c"], {})
        assert s3_connector.notify.await_count == 1
        kw = s3_connector.notify.await_args.kwargs
        assert "b (AccessDenied)" in kw["message"]
        warned = logged_line(caplog.records, logging.WARNING, "connector.bucket_skipped")
        assert warned.bucket == "b" and warned.error_code == "AccessDenied"

    @pytest.mark.asyncio
    async def test_notification_and_logs_carry_no_secrets_or_raw_errors(self, s3_connector, caplog) -> None:  # noqa: F811
        names = ["a", "b", "c"]
        _prepare_run(s3_connector, _source(), names)

        async def listing(Bucket, **_kwargs) -> MagicMock:
            if Bucket == "a":
                return _make_response(False, error=DENIED + SECRET, status_code=403)
            if Bucket == "b":
                raise RuntimeError(f"boom {SECRET} https://s3.internal.example")
            return _make_response(True, data={})

        s3_connector.data_source.list_objects_v2 = AsyncMock(side_effect=listing)
        with caplog.at_level(logging.DEBUG):
            await _run_buckets(s3_connector, names)
        notices = " ".join(str(c.kwargs) for c in s3_connector.notify.await_args_list)
        assert SECRET not in notices and "internal.example" not in notices and "arn:aws" not in notices
        # Every line, its fields and its stack: the listing error of bucket b is logged without its text.
        assert_text_free(caplog.records, SECRET, "internal.example", "arn:aws")

    @pytest.mark.asyncio
    async def test_error_while_listing_bucket_two_does_not_stop_one_and_three(self, s3_connector) -> None:  # noqa: F811
        names = ["a", "b", "c"]
        _prepare_run(s3_connector, _source(), names)
        calls = []

        async def listing(Bucket, **_kwargs) -> MagicMock:
            calls.append(Bucket)
            if Bucket == "b":
                raise ConnectionError(f"reset {SECRET}")
            return _make_response(True, data={})

        s3_connector.data_source.list_objects_v2 = AsyncMock(side_effect=listing)
        await _run_buckets(s3_connector, names)
        assert sorted(calls) == ["a", "b", "c"]
        assert s3_connector.notify.await_count == 1
        message = s3_connector.notify.await_args.kwargs["message"]
        assert "b (ConnectionError)" in message and SECRET not in message
        assert s3_connector._unlisted_buckets == {"b": "ConnectionError"}

    @pytest.mark.asyncio
    async def test_all_buckets_denied_ends_the_run_with_none_read_and_an_error_notification(self, s3_connector) -> None:  # noqa: F811
        names = ["a", "b"]
        _prepare_run(s3_connector, _source(denied={"a", "b"}), names)
        await _run_buckets(s3_connector, names)  # each refused bucket is skipped and named; records are kept
        coverage = s3_connector.full_sync_coverage()
        assert not coverage.complete and not coverage.lists_everything  # nothing unlinked, no full sync owed
        kw = s3_connector.notify.await_args.kwargs
        assert kw["severity"] == NotificationSeverity.ERROR
        assert "a (AccessDenied), b (AccessDenied)" in kw["message"]

    @pytest.mark.asyncio
    async def test_all_buckets_failing_in_sync_fails_the_run_with_a_clear_message(self, s3_connector) -> None:  # noqa: F811
        names = ["a", "b"]
        _prepare_run(s3_connector, _source(), names)
        s3_connector._sync_bucket = AsyncMock(side_effect=ValueError("graph down"))
        with pytest.raises(RuntimeError, match=r"sync failed for bucket\(s\): a \(ValueError\), b \(ValueError\)"):
            await _run_buckets(s3_connector, names)

    @pytest.mark.asyncio
    async def test_a_bucket_whose_sync_raises_is_partial_when_others_succeed(self, s3_connector) -> None:  # noqa: F811
        names = ["a", "b", "c"]
        _prepare_run(s3_connector, _source(), names)
        real = s3_connector._sync_bucket

        async def sync_bucket(name) -> None:
            if name == "b":
                raise ValueError("graph write failed")
            await real(name)

        s3_connector._sync_bucket = sync_bucket
        await _run_buckets(s3_connector, names)  # no raise
        assert s3_connector._failed_buckets == {"b": "ValueError"}
        assert s3_connector.full_sync_coverage().complete is False
        assert "b (ValueError)" in s3_connector.notify.await_args.kwargs["message"]


class TestRound3:
    @pytest.mark.asyncio
    async def test_init_skip_line_is_a_warning_with_fields_and_missing_bucket_is_not_found(self, s3_connector, caplog) -> None:  # noqa: F811
        _select(s3_connector, ["a", "gone", "c"])
        s3_connector.data_source = _source(missing={"gone"})
        s3_connector.notify = AsyncMock()
        with caplog.at_level(logging.DEBUG):
            assert await s3_connector.test_connection_and_access() is True
        line = logged_line(caplog.records, logging.WARNING, "connector.bucket_skipped")
        assert (line.bucket, line.reason, line.error_code) == ("gone", "not_found", "NoSuchBucket")
        message = s3_connector.notify.await_args.kwargs["message"]
        assert "gone (NoSuchBucket)" in message and "Check the name" in message

    @pytest.mark.asyncio
    async def test_head_403_without_a_code_reads_access_denied(self, s3_connector) -> None:  # noqa: F811
        _select(s3_connector, ["a", "b"])
        source = _source()
        source.list_objects_v2 = AsyncMock(return_value=_make_response(True, data={"Contents": [{"Key": "k"}]}))
        source.head_object = AsyncMock(side_effect=lambda Bucket, Key: (
            _make_response(False, error="403: Forbidden", status_code=403) if Bucket == "b"
            else _make_response(True, data={})
        ))
        s3_connector.data_source = source
        s3_connector.notify = AsyncMock()
        assert await s3_connector.test_connection_and_access() is True
        assert "b (AccessDenied)" in s3_connector.notify.await_args.kwargs["message"]

    @pytest.mark.asyncio
    async def test_init_failure_texts_carry_code_not_raw_store_text(self, s3_connector) -> None:  # noqa: F811
        s3_connector.data_source = _source()  # no selection: ListBuckets denied with an ARN in its text
        s3_connector.notify = AsyncMock()
        with pytest.raises(ConnectorInitError) as err:
            await s3_connector.test_connection_and_access()
        shown = str(err.value) + s3_connector.notify.await_args.kwargs["message"]
        assert "AccessDenied" in shown and "arn:aws" not in shown and "internal.example" not in shown

    @pytest.mark.asyncio
    async def test_selected_bucket_denied_everywhere_has_no_arn_in_the_error(self, s3_connector) -> None:  # noqa: F811
        _select(s3_connector, ["a"])
        s3_connector.data_source = _source(denied={"a"})
        s3_connector.notify = AsyncMock()
        with pytest.raises(ConnectorInitError) as err:
            await s3_connector.test_connection_and_access()
        assert "arn:aws" not in str(err.value) and "(AccessDenied)" in str(err.value)

    @pytest.mark.asyncio
    async def test_a_missing_bucket_notice_says_its_records_go_on_the_next_sync(self, s3_connector) -> None:  # noqa: F811
        names = ["a", "b"]
        _prepare_run(s3_connector, _source(missing={"b"}), names)
        await _run_buckets(s3_connector, names)
        message = s3_connector.notify.await_args.kwargs["message"]
        assert "b (NoSuchBucket)" in message and "records and group are removed" in message


    @pytest.mark.asyncio
    async def test_a_404_that_names_no_code_does_not_promise_a_removal(self, s3_connector) -> None:  # noqa: F811
        # Only a NoSuchBucket the store names marks a bucket for removal; a bare 404 can come from a proxy.
        names = ["a", "b"]
        source = _source()
        source.list_objects_v2 = AsyncMock(
            side_effect=lambda Bucket, **_: _make_response(False, error="", status_code=404)
            if Bucket == "b" else _make_response(True, data={})
        )
        _prepare_run(s3_connector, source, names)
        await _run_buckets(s3_connector, names)
        message = s3_connector.notify.await_args.kwargs["message"]
        assert "b (NoSuchBucket)" in message and "records and group are removed" not in message

    @pytest.mark.asyncio
    async def test_unfiltered_setup_warns_of_a_refused_bucket_listed_before_a_readable_one(
        self, s3_connector, caplog,  # noqa: F811
    ) -> None:
        s3_connector.data_source = _source(denied={"a"}, list_buckets_ok=True)
        s3_connector.data_source.list_buckets = AsyncMock(
            return_value=_make_response(True, data={"Buckets": [{"Name": "a"}, {"Name": "b"}]})
        )
        s3_connector.notify = AsyncMock()
        with caplog.at_level(logging.WARNING):
            assert await s3_connector.test_connection_and_access() is True
        assert "a (AccessDenied)" in s3_connector.notify.await_args.kwargs["message"]
        assert logged_line(caplog.records, logging.WARNING, "connector.bucket_skipped").bucket == "a"


class TestAnObjectGoneBeforeItsRead:
    @pytest.mark.asyncio
    async def test_a_bare_404_for_the_sample_object_does_not_call_the_bucket_missing(self, s3_connector) -> None:  # noqa: F811
        _select(s3_connector, ["a", "b"])
        s3_connector.data_source = _source()
        s3_connector.data_source.list_objects_v2 = AsyncMock(
            return_value=_make_response(True, data={"Contents": [{"Key": "x.txt"}]})
        )
        s3_connector.data_source.head_object = AsyncMock(
            side_effect=lambda Bucket, Key: _make_response(False, error="", status_code=404)
            if Bucket == "b" else _make_response(True, data={})
        )
        s3_connector.notify = AsyncMock()
        assert await s3_connector.test_connection_and_access() is True
        message = s3_connector.notify.await_args.kwargs["message"]
        assert "b (NoSuchKey)" in message and "Check the name" not in message

    @pytest.mark.asyncio
    async def test_one_bucket_whose_sample_object_is_gone_is_refused_with_the_object_code(self, s3_connector) -> None:  # noqa: F811
        _select(s3_connector, ["b"])
        s3_connector.data_source = _source()
        s3_connector.data_source.list_objects_v2 = AsyncMock(
            return_value=_make_response(True, data={"Contents": [{"Key": "x.txt"}]})
        )
        s3_connector.data_source.head_object = AsyncMock(return_value=_make_response(False, error="", status_code=404))
        s3_connector.notify = AsyncMock()
        with pytest.raises(ConnectorInitError) as refused:
            await s3_connector.test_connection_and_access()
        assert "(NoSuchKey)" in str(refused.value) and "NoSuchBucket" not in str(refused.value)


class TestABucketRemovedEarlier:
    @pytest.mark.asyncio
    async def test_a_removed_bucket_with_folders_chosen_fails_the_run_as_missing(self, s3_connector, caplog) -> None:  # noqa: F811
        _prepare_run(s3_connector, _source(missing={"a"}), ["a"])
        _two_folders(s3_connector, folders=("legal/", "reports/"))
        s3_connector.record_sync_point.read_sync_point = AsyncMock(return_value={"no_such_bucket": True})
        s3_connector._group_is_stored = AsyncMock(return_value=False)
        with pytest.raises(RuntimeError, match=r"a \(NoSuchBucket\)"):
            await TestADeniedFolderNextToAReadableOne()._run(s3_connector, ["a"], caplog)
        messages = [c.kwargs["message"] for c in s3_connector.notify.await_args_list]
        assert not any("the rest of their bucket synced" in m for m in messages)


class TestRemovalChecks:
    @pytest.mark.asyncio
    async def test_a_group_written_by_this_run_counts_as_stored(self, s3_connector) -> None:  # noqa: F811
        s3_connector._bucket_groups_written = {"a"}
        s3_connector.data_entities_processor.get_nodes_by_filters = AsyncMock(return_value=[{"externalGroupId": "a"}])
        assert await s3_connector._group_is_stored("a") is True

    @pytest.mark.asyncio
    async def test_a_failed_group_lookup_counts_as_stored_and_asks_for_errors(self, s3_connector) -> None:  # noqa: F811
        s3_connector.data_entities_processor.get_nodes_by_filters = AsyncMock(side_effect=RuntimeError("db down"))
        assert await s3_connector._group_is_stored("a") is True
        s3_connector.data_entities_processor.get_nodes_by_filters = AsyncMock(return_value=[])
        assert await s3_connector._group_is_stored("a") is False
        assert s3_connector.data_entities_processor.get_nodes_by_filters.await_args.kwargs["raise_on_error"] is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize("lookup", ["_group_is_stored", "_unwritten_group_is_stored"])
    async def test_a_group_lookup_asks_the_store_to_raise_so_a_failed_read_counts_as_stored(
        self, s3_connector, lookup,  # noqa: F811
    ) -> None:
        # Without raise_on_error the graph providers log and return [], and an outage would read as "no group".
        s3_connector._bucket_groups_written = set()
        s3_connector.data_entities_processor.get_nodes_by_filters = AsyncMock(return_value=[])
        assert await getattr(s3_connector, lookup)("a") is False
        assert s3_connector.data_entities_processor.get_nodes_by_filters.await_args.kwargs.get("raise_on_error") is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize("lookup", ["_group_is_stored", "_unwritten_group_is_stored"])
    async def test_a_failed_group_lookup_logs_no_database_text(self, s3_connector, caplog, lookup) -> None:  # noqa: F811
        s3_connector._bucket_groups_written = set()
        s3_connector.data_entities_processor.get_nodes_by_filters = AsyncMock(
            side_effect=RuntimeError("query failed at graph.internal:8529 for user ops")
        )
        with caplog.at_level(logging.WARNING):
            assert await getattr(s3_connector, lookup)("a") is True
        fields = failure_line(
            caplog.records, "connector.bucket_group_check_failed", "internal", logging.WARNING, "graph.internal", "ops",
        )
        assert fields["bucket"] == "a"

    @pytest.mark.asyncio
    async def test_only_the_exact_no_such_bucket_code_removes_a_bucket(self, s3_connector) -> None:  # noqa: F811
        source = _source()
        source.list_objects_v2 = AsyncMock(
            return_value=_make_response(False, error="NoSuchBucketPolicy: The bucket policy does not exist", status_code=404)
        )
        _prepare_run(s3_connector, source, ["a", "b"])
        s3_connector.record_sync_point.read_sync_point = AsyncMock(return_value={"no_such_bucket": True})
        removed = AsyncMock(return_value=True)
        with patch("app.connectors.sources.s3.base_connector.recorded_ids", new=AsyncMock(return_value={"r1"})), \
             patch("app.connectors.sources.s3.base_connector.clean_up_scope", new=AsyncMock()), \
             patch("app.connectors.sources.s3.base_connector.remove_container", new=removed), \
             pytest.raises(RuntimeError, match="NoSuchBucketPolicy"):
            await s3_connector._sync_buckets(["a"])
            await s3_connector._report_bucket_problems(["a"], chosen=True)
        removed.assert_not_awaited()
        assert "a" not in s3_connector._removal_pending
        writes = [c.args[1] for c in s3_connector.record_sync_point.update_sync_point.await_args_list]
        assert not any(w.get("no_such_bucket") for w in writes)

    @pytest.mark.asyncio
    async def test_setup_names_a_refused_folder_first_and_gives_the_grant(self, s3_connector) -> None:  # noqa: F811
        s3_connector.sync_filters = FilterCollection(
            filters=[
                Filter(key="buckets", value=["a", "b"], type=FilterType.MULTISELECT, operator="in"),
                Filter(key="folder_paths", value=["alpha/", "zeta/"], type=FilterType.LIST, operator=ListOperator.IN),
            ]
        )
        source = _source()

        async def listing(Bucket, Prefix=None, **_kwargs) -> MagicMock:
            if Bucket == "b" and Prefix == "alpha/":
                return _make_response(False, error="SlowDown: reduce your request rate", status_code=503)
            if Bucket == "b" and Prefix == "zeta/":
                return _make_response(False, error=DENIED, status_code=403)
            return _make_response(True, data={})

        source.list_objects_v2 = AsyncMock(side_effect=listing)
        s3_connector.data_source = source
        s3_connector.notify = AsyncMock()
        assert await s3_connector.test_connection_and_access() is True
        message = s3_connector.notify.await_args.kwargs["message"]
        # The refusal is named first and carries the grant; the folder that failed another way is named beside it.
        assert "b (AccessDenied, SlowDown)" in message and s3_connector.access_grant_hint in message


class TestConnectionAdvice:
    """A store client's own advice for a connection it could not open has no HTTP status and no store code."""

    @pytest.mark.parametrize(
        ("error", "advice"),
        [
            (
                lambda: minio_error_text(
                    SSLError(endpoint_url="https://10.0.0.5:9000", error="[SSL: WRONG_VERSION_NUMBER] wrong version")
                ),
                "Use an http:// endpoint URL",
            ),
            (
                lambda: r2_ssl_error_text(
                    SSLError(endpoint_url="https://x.r2.cloudflarestorage.com", error="SSLV3_ALERT_HANDSHAKE_FAILURE")
                ),
                "check the Account ID",
            ),
            (
                lambda: r2_ssl_error_text(
                    SSLError(endpoint_url="https://x.r2.cloudflarestorage.com", error="CERTIFICATE_VERIFY_FAILED")
                ),
                "could not open a secure connection",
            ),
        ],
    )
    def test_the_advice_is_shown_not_a_bare_error(self, error, advice) -> None:
        shown = _reason(_make_response(False, error=error()))
        assert advice in shown and shown != "(Error)"


class TestCredentialText:
    BODY = (
        "InvalidAccessKeyId: The key AKIAIOSFODNN7EXAMPLE of account 123456789012 is unknown to "
        "https://s3.internal.example:9000/b, host s3.eu-west-1.amazonaws.com, arn:aws:iam::123456789012:user/ops, "
        "Signature=5f2b9c1d3e4a5f2b9c1d3e4a5f2b9c1d3e4a5f2b9c1d3e4a5f2b9c1d3e4a. Check the Access Key ID."
    )

    def test_shapes_of_keys_accounts_arns_hosts_and_signatures_are_removed_and_the_rest_kept(self) -> None:
        shown = _reason(_make_response(False, error=self.BODY, status_code=403))
        for leaked in ("AKIAIOSFODNN7EXAMPLE", "123456789012", "internal.example", "amazonaws", "arn:aws", "5f2b9c1d"):
            assert leaked not in shown
        assert shown.startswith("InvalidAccessKeyId:") and "Check the Access Key ID." in shown

    def test_access_denied_text_is_never_shown(self) -> None:
        assert _reason(_make_response(False, error=DENIED, status_code=403)) == "(AccessDenied)"

    def test_long_text_is_cut_at_a_word_and_ends_with_an_ellipsis(self) -> None:
        shown = _scrubbed("InvalidArgument: " + "alpha " * 100)
        assert len(shown) <= 205 and shown.endswith("alpha …")

    def test_free_text_gives_no_code(self) -> None:
        assert _error_code("Access denied for user") == "Error"
        assert _error_code("Unexpected error: Could not connect") == "Error"

    @pytest.mark.asyncio
    async def test_a_credential_error_at_init_has_no_irrelevant_policy_hint(self, s3_connector) -> None:  # noqa: F811
        _select(s3_connector, ["a"])
        s3_connector.data_source = _source()
        s3_connector.data_source.list_objects_v2 = AsyncMock(
            return_value=_make_response(False, error="InvalidAccessKeyId: The key does not exist", status_code=403)
        )
        s3_connector.notify = AsyncMock()
        with pytest.raises(ConnectorInitError) as err:
            await s3_connector.test_connection_and_access()
        assert "InvalidAccessKeyId" in str(err.value) and "s3:ListBucket" not in str(err.value)


def _two_folders(connector, bucket="a", folders=("open/", "closed/")) -> None:
    connector.sync_filters = FilterCollection(
        filters=[
            Filter(key="buckets", value=[bucket], type=FilterType.MULTISELECT, operator="in"),
            Filter(key="folder_paths", value=list(folders), type=FilterType.LIST, operator=ListOperator.IN),
        ]
    )


class TestADeniedFolderNextToAReadableOne:
    """A folder the key cannot list is skipped on its own; it fails the run only if every folder of every bucket failed."""

    @staticmethod
    def _source(denied_prefixes) -> MagicMock:
        source = _source()

        async def listing(Bucket, Prefix=None, **_kwargs) -> MagicMock:
            if Prefix in denied_prefixes:
                return _make_response(False, error=DENIED, status_code=403)
            return _make_response(True, data={})

        source.list_objects_v2 = AsyncMock(side_effect=listing)
        return source

    async def _run(self, connector, names, caplog) -> None:
        connector.notify = AsyncMock()
        with caplog.at_level(logging.WARNING), \
             patch("app.connectors.sources.s3.base_connector.recorded_ids", new=AsyncMock(return_value=set())), \
             patch("app.connectors.sources.s3.base_connector.remove_records_not_listed", new=AsyncMock()), \
             patch("app.connectors.sources.s3.base_connector.clean_up_scope", new=AsyncMock()):
            await connector._sync_buckets(names)
            await connector._report_bucket_problems(names, chosen=True)

    @pytest.mark.asyncio
    async def test_one_bucket_with_a_denied_folder_and_a_readable_one_does_not_fail(self, s3_connector, caplog) -> None:  # noqa: F811
        _prepare_run(s3_connector, self._source({"closed/"}), ["a"])
        _two_folders(s3_connector)
        await self._run(s3_connector, ["a"], caplog)  # no raise: the open folder synced
        assert s3_connector._unreadable_buckets == {} and s3_connector._unlisted_buckets == {}
        assert s3_connector._folder_problems == {"a/closed/": ("access_denied", "AccessDenied")}
        s3_connector.notify.assert_awaited_once()
        kw = s3_connector.notify.await_args.kwargs
        assert kw["severity"] == NotificationSeverity.WARNING
        assert "a/closed/ (AccessDenied)" in kw["message"] and "arn:aws" not in kw["message"]
        line = logged_line(caplog.records, logging.WARNING, "connector.bucket_skipped")
        assert (line.bucket, line.reason, line.error_code) == ("a/closed/", "access_denied", "AccessDenied")

    @staticmethod
    def _alpha_fails(source, failure) -> None:
        plain = source.list_objects_v2.side_effect

        async def listing(Bucket, Prefix=None, **kwargs) -> MagicMock:
            if Prefix == "alpha/":
                if failure == "throttled":
                    return _make_response(False, error="SlowDown: reduce your request rate", status_code=503)
                if failure == "truncated":  # a page that says more follows but gives no token
                    return _make_response(True, data={"Contents": [], "IsTruncated": True})
                return _make_response(False, error="NoSuchBucket: gone", status_code=404)
            return await plain(Bucket, Prefix=Prefix, **kwargs)

        source.list_objects_v2 = AsyncMock(side_effect=listing)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failure", ["throttled", "truncated"])
    async def test_a_refused_folder_names_the_bucket_whatever_the_folder_order(
        self, s3_connector, caplog, failure,  # noqa: F811
    ) -> None:
        source = self._source({"zeta/"})
        self._alpha_fails(source, failure)
        _prepare_run(s3_connector, source, ["a"])
        _two_folders(s3_connector, folders=("alpha/", "zeta/"))  # the failing folder comes first
        # Named as refused, but the other folder failed for another reason: nothing was read, so the run fails.
        with pytest.raises(RuntimeError, match=r"a \(AccessDenied\)") as failed:
            await self._run(s3_connector, ["a"], caplog)
        assert not isinstance(failed.value, IncompleteSyncError)
        assert s3_connector._unreadable_buckets == {"a": "AccessDenied"}
        assert "a (AccessDenied)" in s3_connector.notify.await_args_list[0].kwargs["message"]

    @pytest.mark.asyncio
    async def test_a_refused_bucket_first_named_missing_in_another_folder_fails_as_incomplete(
        self, s3_connector, caplog,  # noqa: F811
    ) -> None:
        # The first NoSuchBucket leaves the bucket for removal by the next run, so the run owes no full sync.
        source = self._source({"zeta/"})
        self._alpha_fails(source, "missing")
        _prepare_run(s3_connector, source, ["a"])
        _two_folders(s3_connector, folders=("alpha/", "zeta/"))
        with pytest.raises(IncompleteSyncError, match="sync failed"):
            await self._run(s3_connector, ["a"], caplog)
        assert s3_connector._removal_pending == {"a"}

    @pytest.mark.asyncio
    async def test_a_bucket_that_failed_later_is_not_said_to_have_synced_its_other_folders(
        self, s3_connector, caplog,  # noqa: F811
    ) -> None:
        _prepare_run(s3_connector, self._source({"closed/"}), ["a"])
        _two_folders(s3_connector)
        s3_connector.notify = AsyncMock()
        s3_connector._folder_problems = {"a/closed/": ("access_denied", "AccessDenied")}
        s3_connector._failed_buckets = {"a": "KeyError"}
        with pytest.raises(RuntimeError, match="sync failed"):
            await s3_connector._report_bucket_problems(["a"], chosen=True)
        messages = [c.kwargs["message"] for c in s3_connector.notify.await_args_list]
        assert any("a (KeyError)" in m for m in messages)
        assert not any("the rest of their bucket synced" in m for m in messages)

    @pytest.mark.asyncio
    async def test_a_refused_bucket_whose_cleanup_then_fails_still_fails_the_run(self, s3_connector, caplog) -> None:  # noqa: F811
        _prepare_run(s3_connector, self._source({"open/", "closed/"}), ["a"])
        _two_folders(s3_connector)
        s3_connector.notify = AsyncMock()
        with patch("app.connectors.sources.s3.base_connector.recorded_ids", new=AsyncMock(return_value=set())), \
             patch("app.connectors.sources.s3.base_connector.clean_up_scope", new=AsyncMock(side_effect=OSError("down"))), \
             pytest.raises(RuntimeError, match="sync failed"):
            await s3_connector._sync_buckets(["a"])
            await s3_connector._report_bucket_problems(["a"], chosen=True)
        assert not s3_connector.full_sync_coverage().complete

    @pytest.mark.asyncio
    async def test_every_folder_denied_skips_the_bucket_as_refused(self, s3_connector, caplog) -> None:  # noqa: F811
        _prepare_run(s3_connector, self._source({"open/", "closed/"}), ["a"])
        _two_folders(s3_connector)
        await self._run(s3_connector, ["a"], caplog)
        assert s3_connector._unreadable_buckets == {"a": "AccessDenied"}
        assert s3_connector._folder_problems == {}
        assert "a (AccessDenied)" in s3_connector.notify.await_args.kwargs["message"]

    @pytest.mark.asyncio
    async def test_the_incremental_sync_ends_partial_too(self, s3_connector, caplog) -> None:  # noqa: F811
        s3_connector.data_source = self._source({"closed/"})
        s3_connector.notify = AsyncMock()
        s3_connector.record_sync_point = MagicMock()
        s3_connector.record_sync_point.read_sync_point = AsyncMock(return_value=None)
        s3_connector.record_sync_point.update_sync_point = AsyncMock()
        s3_connector._get_bucket_region = AsyncMock(return_value="us-east-1")
        _two_folders(s3_connector)
        filters = s3_connector.sync_filters
        with patch("app.connectors.sources.s3.base_connector.load_connector_filters",
                   new=AsyncMock(return_value=(filters, FilterCollection()))), \
             patch("app.connectors.sources.s3.base_connector.remove_deselected_containers", new=AsyncMock()), \
             patch("app.connectors.sources.s3.base_connector.recorded_ids", new=AsyncMock(return_value=set())), \
             patch("app.connectors.sources.s3.base_connector.remove_records_not_listed", new=AsyncMock()), \
             patch("app.connectors.sources.s3.base_connector.clean_up_scope", new=AsyncMock()):
            await s3_connector.run_incremental_sync()  # no raise
        assert "a/closed/ (AccessDenied)" in s3_connector.notify.await_args.kwargs["message"]


class TestOnlyAccessDeniedGetsAPolicyHint:
    """A 403 that a bucket policy does not fix (clock skew, expired token, unknown key) gets no policy advice."""

    SKEW = "RequestTimeTooSkewed: the clocks of PipesHub and the MinIO server differ by more than 15 minutes (The difference is too large)"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failing", ["list", "head"])
    async def test_a_skewed_clock_keeps_its_own_words_and_no_policy_hint(self, s3_connector, failing) -> None:  # noqa: F811
        _select(s3_connector, ["a"])
        source = _source()
        if failing == "list":
            source.list_objects_v2 = AsyncMock(return_value=_make_response(False, error=self.SKEW, status_code=403))
        else:
            source.list_objects_v2 = AsyncMock(return_value=_make_response(True, data={"Contents": [{"Key": "k"}]}))
            source.head_object = AsyncMock(return_value=_make_response(False, error=self.SKEW, status_code=403))
        s3_connector.data_source = source
        s3_connector.notify = AsyncMock()
        with pytest.raises(ConnectorInitError) as err:
            await s3_connector.test_connection_and_access()
        assert "clocks of PipesHub and the MinIO server differ" in str(err.value)
        assert "s3:ListBucket" not in str(err.value) and "s3:GetObject" not in str(err.value)

    @pytest.mark.asyncio
    async def test_an_expired_token_has_no_policy_hint(self, s3_connector) -> None:  # noqa: F811
        _select(s3_connector, ["a"])
        s3_connector.data_source = _source()
        s3_connector.data_source.list_objects_v2 = AsyncMock(
            return_value=_make_response(False, error="ExpiredToken: The provided token has expired.", status_code=403)
        )
        s3_connector.notify = AsyncMock()
        with pytest.raises(ConnectorInitError) as err:
            await s3_connector.test_connection_and_access()
        assert "The provided token has expired" in str(err.value) and "s3:ListBucket" not in str(err.value)

    @pytest.mark.asyncio
    async def test_list_buckets_refused_for_an_unknown_key_has_no_list_all_buckets_hint(self, s3_connector) -> None:  # noqa: F811
        s3_connector.data_source = _source()
        s3_connector.data_source.list_buckets = AsyncMock(
            return_value=_make_response(False, error="InvalidAccessKeyId: unknown key", status_code=403)
        )
        s3_connector.notify = AsyncMock()
        with pytest.raises(ConnectorInitError) as err:
            await s3_connector.test_connection_and_access()
        assert "InvalidAccessKeyId" in str(err.value) and "s3:ListAllMyBuckets" not in str(err.value)

    @pytest.mark.asyncio
    async def test_access_denied_still_gets_the_hint(self, s3_connector) -> None:  # noqa: F811
        _select(s3_connector, ["a"])
        s3_connector.data_source = _source(denied={"a"})
        s3_connector.notify = AsyncMock()
        with pytest.raises(ConnectorInitError, match="s3:ListBucket"):
            await s3_connector.test_connection_and_access()

    @pytest.mark.asyncio
    async def test_a_skewed_clock_in_a_sync_is_not_called_access_denied(self, s3_connector) -> None:  # noqa: F811
        names = ["a", "b"]
        _prepare_run(s3_connector, _source(), names)

        async def listing(Bucket, **_kwargs) -> MagicMock:
            if Bucket == "b":
                return _make_response(False, error=self.SKEW, status_code=403)
            return _make_response(True, data={})

        s3_connector.data_source.list_objects_v2 = AsyncMock(side_effect=listing)
        await _run_buckets(s3_connector, names)
        assert s3_connector._unreadable_buckets == {}
        assert s3_connector._unlisted_buckets == {"b": "RequestTimeTooSkewed"}
        assert "s3:ListBucket" not in s3_connector.notify.await_args.kwargs["message"]


class TestTheErrorCodeIsKept:
    @pytest.mark.asyncio
    async def test_every_selected_bucket_denied_logs_access_denied(self, s3_connector, caplog) -> None:  # noqa: F811
        _select(s3_connector, ["a"])
        s3_connector.data_source = _source(denied={"a"})
        s3_connector.notify = AsyncMock()
        with caplog.at_level(logging.ERROR), pytest.raises(ConnectorInitError):
            await s3_connector.test_connection_and_access()
        line = logged_line(caplog.records, logging.ERROR, "connector.connection_test_failed")
        assert line.error_code == "AccessDenied"

    @pytest.mark.asyncio
    async def test_every_listed_bucket_denied_logs_access_denied(self, s3_connector, caplog) -> None:  # noqa: F811
        s3_connector.data_source = _source(denied={"a"}, list_buckets_ok=True)
        s3_connector.data_source.list_buckets = AsyncMock(
            return_value=_make_response(True, data={"Buckets": [{"Name": "a"}]})
        )
        s3_connector.notify = AsyncMock()
        with caplog.at_level(logging.ERROR), pytest.raises(ConnectorInitError):
            await s3_connector.test_connection_and_access()
        line = logged_line(caplog.records, logging.ERROR, "connector.connection_test_failed")
        assert line.error_code == "AccessDenied"


class TestErrorTextIsNeverLogged:
    @pytest.mark.asyncio
    async def test_a_bucket_sync_that_raises_logs_no_error_text(self, s3_connector, caplog) -> None:  # noqa: F811
        names = ["a", "b"]
        _prepare_run(s3_connector, _source(), names)
        real = s3_connector._sync_bucket
        # Built here, so the traceback's source line of the raise does not hold the text itself.
        failure = ValueError(f"write failed {SECRET} https://s3.internal.example arn:aws:iam::123456789012:user/x")

        async def sync_bucket(name) -> None:
            if name == "b":
                raise failure
            await real(name)

        s3_connector._sync_bucket = sync_bucket
        with caplog.at_level(logging.DEBUG):
            await _run_buckets(s3_connector, names)
        failure_line(caplog.records, "connector.bucket_sync_failed", "internal", logging.WARNING)
        assert_text_free(caplog.records, SECRET, "internal.example", "arn:aws")

    @pytest.mark.asyncio
    async def test_a_connection_test_that_raises_logs_no_error_text(self, s3_connector, caplog) -> None:  # noqa: F811
        _select(s3_connector, ["a"])
        s3_connector.data_source = _source()
        s3_connector.data_source.list_objects_v2 = AsyncMock(
            side_effect=RuntimeError(f"connect to https://s3.internal.example failed {SECRET}")
        )
        s3_connector.notify = AsyncMock()
        with caplog.at_level(logging.DEBUG), pytest.raises(ConnectorInitError):
            await s3_connector.test_connection_and_access()
        failure_line(caplog.records, "connector.connection_test_failed", "internal", logging.ERROR)
        assert_text_free(caplog.records, SECRET, "internal.example")


def test_a_huge_dotted_text_is_scanned_only_up_to_the_scan_limit(monkeypatch) -> None:
    """The host pattern costs more than linear time on "a.a.a." text, so no pattern sees more than the scan limit."""
    from app.connectors.sources.s3 import base_connector

    scanned: list[int] = []

    class Spy:
        def __init__(self, pattern) -> None:
            self.pattern = pattern

        def sub(self, replacement: str, text: str) -> str:
            scanned.append(len(text))
            return self.pattern.sub(replacement, text)

    monkeypatch.setattr(base_connector, "_SCRUB", [Spy(p) for p in base_connector._SCRUB])
    shown = _scrubbed("InvalidArgument: " + "a." * 20000 + "! " + "b " * 10)
    assert scanned and max(scanned) <= base_connector._SCAN_LIMIT
    assert len(shown) <= 205


def test_an_access_problem_keeps_its_code() -> None:
    assert _AccessProblem("words", "AccessDenied").code == "AccessDenied"


class TestThePartialInitWarningFollowsTheCause:
    """One unreadable bucket next to a readable one: the grant hint and access_denied only for AccessDenied."""

    @staticmethod
    def _source_with(code_text: str, status: int) -> MagicMock:
        source = _source()

        async def listing(Bucket, **_kwargs) -> MagicMock:
            if Bucket == "b":
                return _make_response(False, error=code_text, status_code=status)
            return _make_response(True, data={})

        source.list_objects_v2 = AsyncMock(side_effect=listing)
        return source

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("text", "status", "code"), [
        ("SlowDown: Please reduce your request rate.", 503, "SlowDown"),
        ("RequestTimeTooSkewed: clocks differ", 403, "RequestTimeTooSkewed"),
        ("ExpiredToken: The provided token has expired.", 400, "ExpiredToken"),
    ])
    async def test_a_code_a_grant_does_not_fix_gets_no_grant_hint(self, s3_connector, caplog, text, status, code) -> None:  # noqa: F811
        _select(s3_connector, ["a", "b"])
        s3_connector.data_source = self._source_with(text, status)
        s3_connector.notify = AsyncMock()
        with caplog.at_level(logging.WARNING):
            assert await s3_connector.test_connection_and_access() is True
        kw = s3_connector.notify.await_args.kwargs
        assert f"b ({code})" in kw["message"] and "s3:ListBucket" not in kw["message"]
        assert "next sync" in kw["message"]
        line = logged_line(caplog.records, logging.WARNING, "connector.bucket_skipped")
        assert line.reason == "not_listed"

    @pytest.mark.asyncio
    async def test_a_missing_bucket_gets_only_the_name_check(self, s3_connector) -> None:  # noqa: F811
        _select(s3_connector, ["a", "gone"])
        s3_connector.data_source = _source(missing={"gone"})
        s3_connector.notify = AsyncMock()
        assert await s3_connector.test_connection_and_access() is True
        message = s3_connector.notify.await_args.kwargs["message"]
        assert "Check the name" in message and "s3:ListBucket" not in message

    @pytest.mark.asyncio
    async def test_access_denied_keeps_the_grant_hint(self, s3_connector, caplog) -> None:  # noqa: F811
        _select(s3_connector, ["a", "b"])
        s3_connector.data_source = _source(denied={"b"})
        s3_connector.notify = AsyncMock()
        with caplog.at_level(logging.WARNING):
            assert await s3_connector.test_connection_and_access() is True
        assert "s3:ListBucket" in s3_connector.notify.await_args.kwargs["message"]
        line = logged_line(caplog.records, logging.WARNING, "connector.bucket_skipped")
        assert line.reason == "access_denied"


class TestATruncatedPageWithoutAToken:
    @pytest.mark.asyncio
    async def test_it_counts_as_a_failed_folder_so_every_folder_failing_skips_the_bucket(self, s3_connector, caplog) -> None:  # noqa: F811
        source = _source()

        async def listing(Bucket, Prefix=None, **_kwargs) -> MagicMock:
            if Prefix == "closed/":
                return _make_response(False, error=DENIED, status_code=403)
            return _make_response(True, data={"Contents": [], "IsTruncated": True})

        source.list_objects_v2 = AsyncMock(side_effect=listing)
        _prepare_run(s3_connector, source, ["a"])
        _two_folders(s3_connector)
        # Named as refused; the truncated folder is not a refusal, so the run, which read nothing, fails.
        with pytest.raises(RuntimeError, match="sync failed"):
            await TestADeniedFolderNextToAReadableOne()._run(s3_connector, ["a"], caplog)
        assert "a" in s3_connector._unreadable_buckets and s3_connector._folder_problems == {}
