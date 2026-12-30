"""The Box client a Box Personal connector uses: it sends the stored token and never refreshes it itself."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from box_sdk_gen import BoxClient as BoxSDKClient
from box_sdk_gen import BoxOAuth
from box_sdk_gen.networking.fetch_options import FetchOptions
from box_sdk_gen.networking.fetch_response import FetchResponse

from app.sources.client.box.box import (
    BoxCallRetryStrategy,
    BoxClient,
    BoxOAuth2Config,
    BoxStoredTokenConfig,
    StoredTokenAuth,
    StoredTokenRetryStrategy,
)


def _rejected(auth: object) -> tuple[FetchOptions, FetchResponse]:
    options = FetchOptions(url="https://api.box.com/2.0/users/me", method="GET", auth=auth)
    return options, FetchResponse(status=401, headers={})


def test_a_401_goes_back_to_the_caller_without_a_refresh() -> None:
    auth = MagicMock()
    options, response = _rejected(auth)

    assert StoredTokenRetryStrategy().should_retry(options, response, 1) is False

    auth.refresh_token.assert_not_called()


def test_the_shared_strategy_would_refresh_on_a_401() -> None:
    """The strategy every other Box client uses spends a refresh in the SDK: the stored-token client must not."""
    auth = MagicMock()
    options, response = _rejected(auth)

    assert BoxCallRetryStrategy().should_retry(options, response, 1) is True

    auth.refresh_token.assert_called_once()


def test_a_dropped_connection_is_still_retried() -> None:
    options = FetchOptions(url="https://api.box.com/2.0/users/me", method="GET", auth=MagicMock())

    assert StoredTokenRetryStrategy().should_retry(options, FetchResponse(status=0, headers={}), 1) is True


def test_stored_token_auth_hands_back_the_held_token_without_a_network_call() -> None:
    session = MagicMock()
    auth = StoredTokenAuth("access-1")

    assert auth.refresh_token(network_session=session).access_token == "access-1"
    assert auth.retrieve_token(network_session=session).access_token == "access-1"
    assert auth.retrieve_authorization_header(network_session=session) == "Bearer access-1"
    assert session.mock_calls == []


def test_a_new_token_is_sent_from_the_next_request_on() -> None:
    auth = StoredTokenAuth("access-1")

    auth.set_access_token("access-2")

    assert auth.retrieve_authorization_header() == "Bearer access-2"
    assert auth.refresh_token().access_token == "access-2"


def test_stored_token_auth_never_revokes_or_downscopes() -> None:
    auth = StoredTokenAuth("access-1")

    with pytest.raises(NotImplementedError):
        auth.revoke_token()
    with pytest.raises(NotImplementedError):
        auth.downscope_token(["root_readonly"])


async def test_the_stored_token_client_wires_the_auth_and_strategy_into_the_sdk() -> None:
    client = await BoxClient.build_with_config(BoxStoredTokenConfig("access-1", pool_size=3))
    holder = client.get_client()
    sdk = await holder.create_client()
    try:
        assert isinstance(sdk, BoxSDKClient)
        assert sdk.auth is holder.auth
        assert isinstance(sdk.network_session.retry_strategy, StoredTokenRetryStrategy)

        holder.set_access_token("access-2")

        assert holder.get_access_token() == "access-2"
        assert sdk.auth.retrieve_authorization_header() == "Bearer access-2"
    finally:
        holder.close()


async def test_the_oauth2_client_builds_the_sdk_auth_with_its_token_pair() -> None:
    """BoxOAuth takes an OAuthConfig. Passing the ids and tokens as keywords raised a TypeError before any call."""
    client = await BoxClient.build_with_config(
        BoxOAuth2Config(client_id="cid", client_secret="csec", access_token="access-1", refresh_token="refresh-1"),
    )
    holder = client.get_client()
    sdk = await holder.create_client()
    try:
        assert isinstance(sdk.auth, BoxOAuth)
        assert sdk.auth.config.client_id == "cid"
        stored = sdk.auth.token_storage.get()
        assert (stored.access_token, stored.refresh_token) == ("access-1", "refresh-1")
    finally:
        holder.close()
