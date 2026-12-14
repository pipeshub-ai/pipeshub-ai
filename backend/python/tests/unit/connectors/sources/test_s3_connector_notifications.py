"""S3 connector user-visible notification paths."""

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytest.importorskip("aiobotocore")

from app.connectors.core.base.connector.connector_service import ConnectorInitError
from app.connectors.sources.s3.connector import S3Connector


@pytest.fixture()
def mock_logger():
    return logging.getLogger("test.s3.notif")


@pytest.fixture()
def mock_data_entities_processor():
    proc = MagicMock()
    proc.org_id = "org-s3-notif"
    return proc


@pytest.fixture()
def mock_data_store_provider():
    provider = MagicMock()
    mock_tx = MagicMock()
    mock_tx.__aenter__ = AsyncMock(return_value=mock_tx)
    mock_tx.__aexit__ = AsyncMock(return_value=None)
    provider.transaction.return_value = mock_tx
    return provider


@pytest.fixture()
def mock_config_empty():
    svc = AsyncMock()
    svc.get_config = AsyncMock(return_value=None)
    return svc


@pytest.mark.asyncio
async def test_s3_init_missing_config_calls_notify_error(
    mock_logger,
    mock_data_entities_processor,
    mock_data_store_provider,
    mock_config_empty,
):
    notif = MagicMock()
    notif.publish_notification = AsyncMock()

    with patch("app.connectors.sources.s3.connector.S3App"):
        connector = S3Connector(
            logger=mock_logger,
            data_entities_processor=mock_data_entities_processor,
            data_store_provider=mock_data_store_provider,
            config_service=mock_config_empty,
            connector_id="s3-notif-1",
            scope="team",
            created_by="507f1f77bcf86cd799439011",
        )
    connector._notification_service = notif

    ok = await connector.init()
    assert ok is False
    await asyncio.sleep(0)

    notif.publish_notification.assert_awaited()
    assert "not found" in notif.publish_notification.await_args.kwargs["message"].lower()


def _sts_failing(error: Exception) -> tuple[MagicMock, object]:
    """An STS client whose AssumeRole raises *error*, and a session factory that hands it out for the base key."""
    from app.sources.client.s3 import s3 as s3_module

    sts = MagicMock()
    sts.__aenter__ = AsyncMock(return_value=sts)
    sts.__aexit__ = AsyncMock(return_value=False)
    sts.assume_role = AsyncMock(side_effect=error)
    real_create = s3_module.create_aio_session

    def session_factory(access_key_id, secret_access_key, region_name) -> object:
        if not access_key_id:
            return real_create(access_key_id, secret_access_key, region_name)
        base = MagicMock()
        base.create_client.return_value = sts
        return base

    return sts, session_factory


async def _role_connection_test(error: Exception, logger, processor, store) -> tuple[S3Connector, MagicMock, BaseException]:
    """Enable an IAM_ROLE connector whose AssumeRole raises *error*; returns what the connection test raised."""
    config_service = AsyncMock()
    config_service.get_config = AsyncMock(return_value={
        "auth": {
            "authType": "IAM_ROLE",
            "accessKey": "AKIDBASE",
            "secretKey": "BASESECRET",
            "roleArn": "arn:aws:iam::123456789012:role/missing",
            "externalId": "wrong",
        }
    })
    sts, session_factory = _sts_failing(error)
    with patch("app.connectors.sources.s3.connector.S3App"):
        connector = S3Connector(
            logger=logger,
            data_entities_processor=processor,
            data_store_provider=store,
            config_service=config_service,
            connector_id="s3-role-1",
            scope="team",
            created_by="507f1f77bcf86cd799439011",
        )
    connector.notify = AsyncMock()

    with patch("app.sources.client.s3.s3.create_aio_session", side_effect=session_factory), patch(
        "app.connectors.sources.s3.connector.load_connector_filters",
        AsyncMock(return_value=(MagicMock(), MagicMock())),
    ):
        assert await connector.init() is True
        with pytest.raises(Exception) as raised:
            await connector.test_connection_and_access()
    return connector, sts, raised.value


@pytest.mark.asyncio
async def test_s3_iam_role_sts_access_denied_raises_connector_auth_error(
    mock_logger,
    mock_data_entities_processor,
    mock_data_store_provider,
) -> None:
    """A role the base key cannot assume (bad ARN or wrong external ID) surfaces as CONNECTOR_AUTH_ERROR."""
    from botocore.exceptions import ClientError

    from app.services.notification.types import NotificationType

    denied = ClientError(
        {"Error": {"Code": "AccessDenied", "Message": "not authorized to perform: sts:AssumeRole"}},
        "AssumeRole",
    )
    connector, sts, raised = await _role_connection_test(
        denied, mock_logger, mock_data_entities_processor, mock_data_store_provider
    )

    assert isinstance(raised, ConnectorInitError)
    assert "AccessDenied" in str(raised)
    sts.assume_role.assert_awaited_once()
    assert sts.assume_role.await_args.kwargs["ExternalId"] == "wrong"
    kwargs = connector.notify.await_args.kwargs
    assert kwargs["type"] == NotificationType.CONNECTOR_AUTH_ERROR
    assert "AccessDenied" in kwargs["message"]
    # Before: the reason came from list-buckets, with a hint to grant s3:ListAllMyBuckets.
    assert "assume the IAM role" in kwargs["message"]
    assert "trust policy" in kwargs["message"]
    assert "ListAllMyBuckets" not in kwargs["message"]
    # STS's message names the caller's ARN; only the code is shown.
    assert "not authorized" not in kwargs["message"]


@pytest.mark.asyncio
async def test_s3_iam_role_sts_outage_is_not_reported_as_a_role_problem(
    mock_logger,
    mock_data_entities_processor,
    mock_data_store_provider,
) -> None:
    """STS throttled or down says nothing about the role: re-raised for the route's outage handling, no notification."""
    from botocore.exceptions import ClientError

    unavailable = ClientError(
        {"Error": {"Code": "ServiceUnavailable", "Message": "busy"}, "ResponseMetadata": {"HTTPStatusCode": 503}},
        "AssumeRole",
    )
    connector, _, raised = await _role_connection_test(
        unavailable, mock_logger, mock_data_entities_processor, mock_data_store_provider
    )

    assert raised is unavailable
    connector.notify.assert_not_called()


@pytest.mark.asyncio
async def test_s3_iam_role_sts_throttling_with_400_is_not_reported_as_a_role_problem(
    mock_logger,
    mock_data_entities_processor,
    mock_data_store_provider,
) -> None:
    """STS throttles with HTTP 400 and code Throttling: a rate limit, not a trust-policy problem."""
    from botocore.exceptions import ClientError

    throttled = ClientError(
        {"Error": {"Code": "Throttling", "Message": "Rate exceeded"}, "ResponseMetadata": {"HTTPStatusCode": 400}},
        "AssumeRole",
    )
    connector, _, raised = await _role_connection_test(
        throttled, mock_logger, mock_data_entities_processor, mock_data_store_provider
    )

    assert raised is throttled
    connector.notify.assert_not_called()


def test_s3_registry_keeps_access_key_default_and_offers_iam_role() -> None:
    # The create route auto-selects supportedAuthTypes[0] when no authType is sent.
    auth = S3Connector._connector_metadata["config"]["auth"]
    assert auth["supportedAuthTypes"] == ["ACCESS_KEY", "IAM_ROLE"]
    fields = {f["name"]: f for f in auth["schemas"]["IAM_ROLE"]["fields"]}
    assert list(fields) == ["accessKey", "secretKey", "roleArn", "externalId"]
    assert fields["externalId"]["required"] is False
