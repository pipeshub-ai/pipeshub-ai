"""A bucket the key cannot read is skipped and reported; the other buckets still sync."""

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.connectors.core.base.connector.connector_service import ConnectorInitError
from app.connectors.core.registry.filters import Filter, FilterCollection, FilterType
from app.connectors.sources.s3.base_connector import _error_code, _reason, _scrubbed
from app.services.notification.types import NotificationSeverity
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
        warned = [r for r in caplog.records if r.getMessage() == "connector.bucket_skipped"]
        assert len(warned) == 1 and warned[0].bucket == "b" and warned[0].error_code == "AccessDenied"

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
        with caplog.at_level(logging.WARNING):
            await _run_buckets(s3_connector, names)
        text = " ".join(
            [str(c.kwargs) for c in s3_connector.notify.await_args_list]
            + [str(getattr(r, "bucket", "")) + str(getattr(r, "error_code", ""))
               for r in caplog.records if r.getMessage() == "connector.bucket_skipped"]
        )
        assert SECRET not in text and "internal.example" not in text and "arn:aws" not in text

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
    async def test_all_buckets_denied_fails_the_run_with_an_error_notification(self, s3_connector) -> None:  # noqa: F811
        names = ["a", "b"]
        _prepare_run(s3_connector, _source(denied={"a", "b"}), names)
        with pytest.raises(RuntimeError, match=r"sync failed for bucket\(s\): a \(AccessDenied\), b \(AccessDenied\)"):
            await _run_buckets(s3_connector, names)  # nothing synced: the run fails; records are kept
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
        lines = [r for r in caplog.records if r.getMessage() == "connector.bucket_skipped"]
        assert len(lines) == 1
        assert lines[0].levelno == logging.WARNING
        assert (lines[0].bucket, lines[0].reason, lines[0].error_code) == ("gone", "not_found", "NoSuchBucket")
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
