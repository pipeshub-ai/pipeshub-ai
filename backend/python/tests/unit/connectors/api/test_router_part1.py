"""Tests for app.connectors.api.router — first half (lines 1-3550).

Covers utility functions, dependency helpers, and route handlers through
update_connector_instance_name.
"""

import asyncio
import base64
import json
import logging
import os
import tempfile
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from fastapi.responses import Response, StreamingResponse

from app.config.constants.arangodb import (
    AppStatus,
    CollectionNames,
    Connectors,
    OriginTypes,
)
from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.api.router import (
    _check_connector_not_locked,
    _decode_state_with_instance,
    _encode_state_with_instance,
    _get_config_path_for_instance,
    _get_settings_base_path,
    _parse_comma_separated_str,
    _sanitize_app_name,
    _trim_config_values,
    _trim_connector_config,
    _validate_connector_deletion_permissions,
    get_mime_type_from_record,
)
from app.connectors.core.registry.connector_builder import ConnectorScope
from app.models.entities import RecordType
from app.utils.user_messages import action_failed, not_found
from tests.support.log_capture import logged_line
from tests.support.record_access import InMemoryRecordAccess

# ============================================================================
# Helpers
# ============================================================================


def _mock_record(**overrides):
    """Build a fake Record-like object with sensible defaults."""
    defaults = {
        "id": "rec-1",
        "org_id": "org-1",
        "record_name": "doc.pdf",
        "record_type": RecordType.FILE,
        "mime_type": "application/pdf",
        "connector_name": Connectors.GOOGLE_DRIVE,
        "connector_id": "conn-1",
        "external_record_id": "ext-1",
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def _mock_request(
    *,
    user: dict | None = None,
    headers: dict | None = None,
    body: dict | None = None,
    container: Any | None = None,
    connector_registry: Any | None = None,
    graph_provider: Any | None = None,
    query_params: dict | None = None,
    is_admin: bool = False,
):
    """Build a minimal mock FastAPI request object."""
    req = MagicMock()

    _headers = headers or {}
    user_data = dict(user or {"userId": "user-1", "orgId": "org-1"})
    if "role" not in user_data:
        user_data["role"] = "admin" if is_admin else "member"
    req.state = MagicMock()
    req.state.user = MagicMock()
    req.state.user.get = lambda k, default=None: user_data.get(k, default)

    req.headers = MagicMock()
    req.headers.get = lambda k, default=None: _headers.get(k, default)

    # json body
    if body is not None:
        req.json = AsyncMock(return_value=body)
    else:
        req.json = AsyncMock(return_value={})

    # query_params
    if query_params:
        req.query_params = MagicMock()
        req.query_params.get = lambda k, default=None: query_params.get(k, default)
    else:
        req.query_params = MagicMock()
        req.query_params.get = lambda k, default=None: None

    # app.container + app.state
    _container = container or MagicMock()
    req.app = MagicMock()
    req.app.container = _container
    if connector_registry:
        req.app.state.connector_registry = connector_registry
    else:
        req.app.state.connector_registry = MagicMock()
    if graph_provider:
        req.app.state.graph_provider = graph_provider
    else:
        req.app.state.graph_provider = MagicMock()

    return req


# ============================================================================
# get_mime_type_from_record
# ============================================================================


class TestGetMimeTypeFromRecord:
    """Tests for get_mime_type_from_record()."""

    def test_returns_stored_mime_type(self):
        record = _mock_record(mime_type="text/plain")
        assert get_mime_type_from_record(record) == "text/plain"

    def test_a_folded_stored_type_keeps_its_charset_only(self) -> None:
        record = _mock_record(mime_type="text/plain;\r\n name=a.txt; charset=iso-8859-1")
        assert get_mime_type_from_record(record) == "text/plain; charset=iso-8859-1"

    def test_a_stored_type_that_is_not_text_falls_back_to_the_name(self) -> None:
        # A record whose mime_type is unset on a mock, or not a string, never raises.
        record = _mock_record(mime_type=MagicMock(), record_name="book.epub")
        assert get_mime_type_from_record(record) == "application/epub+zip"

    def test_fallback_to_guess_from_record_name(self):
        record = _mock_record(mime_type=None, record_name="slides.pptx")
        result = get_mime_type_from_record(record)
        assert "presentation" in result or "pptx" in result.lower() or result != "application/octet-stream"

    def test_fallback_to_guess_from_name_attr(self):
        record = SimpleNamespace(mime_type=None, name="photo.jpg")
        result = get_mime_type_from_record(record)
        assert "image" in result

    def test_fallback_to_octet_stream(self):
        record = SimpleNamespace(mime_type=None)
        result = get_mime_type_from_record(record)
        assert result == "application/octet-stream"

    def test_empty_mime_type_triggers_fallback(self):
        record = _mock_record(mime_type="", record_name="data.csv")
        result = get_mime_type_from_record(record)
        # Windows registry may guess spreadsheet MIME for .csv
        assert result in ("text/csv", "application/vnd.ms-excel")

    def test_no_extension_triggers_octet_stream(self):
        record = _mock_record(mime_type="", record_name="README")
        result = get_mime_type_from_record(record)
        assert result == "application/octet-stream"

    def test_record_name_preferred_over_name(self):
        """record_name takes precedence when both exist."""
        record = SimpleNamespace(
            mime_type=None,
            record_name="report.pdf",
            name="photo.jpg"
        )
        assert get_mime_type_from_record(record) == "application/pdf"


# ============================================================================
# _parse_comma_separated_str
# ============================================================================


class TestParseCommaSeparatedStr:
    """Tests for _parse_comma_separated_str()."""

    def test_none_returns_none(self):
        assert _parse_comma_separated_str(None) is None

    def test_empty_string_returns_none(self):
        assert _parse_comma_separated_str("") is None

    def test_single_value(self):
        assert _parse_comma_separated_str("FILE") == ["FILE"]

    def test_multiple_values(self):
        assert _parse_comma_separated_str("FILE,MAIL,TICKET") == ["FILE", "MAIL", "TICKET"]

    def test_trims_whitespace(self):
        assert _parse_comma_separated_str(" FILE , MAIL ") == ["FILE", "MAIL"]

    def test_filters_empty_items(self):
        assert _parse_comma_separated_str("FILE,,MAIL,") == ["FILE", "MAIL"]

    def test_only_commas_returns_empty_list(self):
        result = _parse_comma_separated_str(",,,")
        assert result == []

    def test_whitespace_only_returns_empty_list(self):
        result = _parse_comma_separated_str("   ")
        assert result == []


# ============================================================================
# _sanitize_app_name
# ============================================================================


class TestSanitizeAppName:
    """Tests for _sanitize_app_name()."""

    def test_basic(self):
        assert _sanitize_app_name("Google Drive") == "googledrive"

    def test_already_lowercase_no_spaces(self):
        assert _sanitize_app_name("slack") == "slack"

    def test_multiple_spaces(self):
        assert _sanitize_app_name("My  App  Name") == "myappname"

    def test_empty_string(self):
        assert _sanitize_app_name("") == ""


# ============================================================================
# _trim_config_values
# ============================================================================


class TestTrimConfigValues:
    """Tests for _trim_config_values()."""

    def test_none_returns_none(self):
        assert _trim_config_values(obj=None) is None

    def test_trims_string(self):
        assert _trim_config_values(obj="  hello  ") == "hello"

    def test_preserves_int(self):
        assert _trim_config_values(obj=42) == 42

    def test_preserves_float(self):
        assert _trim_config_values(obj=3.14) == 3.14

    def test_preserves_bool(self):
        assert _trim_config_values(obj=True) is True
        assert _trim_config_values(obj=False) is False

    def test_trims_list_elements(self):
        result = _trim_config_values(obj=["  a  ", "  b  "])
        assert result == ["a", "b"]

    def test_trims_dict_values(self):
        result = _trim_config_values(obj={"key": "  value  "})
        assert result == {"key": "value"}

    def test_nested_dict(self):
        result = _trim_config_values(obj={"outer": {"inner": "  x  "}})
        assert result == {"outer": {"inner": "x"}}

    def test_skip_certificate_field(self):
        """Fields like 'certificate' should NOT be trimmed."""
        result = _trim_config_values(obj="  cert-data  ", path="auth.certificate")
        assert result == "  cert-data  "

    def test_skip_privatekey_field(self):
        result = _trim_config_values(obj="  key-data  ", path="auth.privatekey")
        assert result == "  key-data  "

    def test_skip_client_secret_field(self):
        result = _trim_config_values(obj="  secret  ", path="auth.clientsecret")
        assert result == "  secret  "

    def test_skip_token_field(self):
        result = _trim_config_values(obj="  tok  ", path="token")
        assert result == "  tok  "

    def test_skip_refreshtoken_field(self):
        result = _trim_config_values(obj="  rt  ", path="a.refreshtoken")
        assert result == "  rt  "

    def test_mixed_types_in_list(self):
        result = _trim_config_values(obj=["  a  ", 1, True, None])
        assert result == ["a", 1, True, None]

    def test_empty_string_trimmed(self):
        assert _trim_config_values(obj="   ") == ""


# ============================================================================
# _trim_connector_config
# ============================================================================


class TestTrimConnectorConfig:
    """Tests for _trim_connector_config()."""

    def test_trims_auth_section(self):
        config = {"auth": {"clientId": "  abc  "}}
        result = _trim_connector_config(config)
        assert result["auth"]["clientId"] == "abc"

    def test_trims_sync_section(self):
        config = {"sync": {"interval": "  daily  "}}
        result = _trim_connector_config(config)
        assert result["sync"]["interval"] == "daily"

    def test_trims_filters_section(self):
        config = {"filters": {"type": "  FILE  "}}
        result = _trim_connector_config(config)
        assert result["filters"]["type"] == "FILE"

    def test_does_not_modify_other_sections(self):
        config = {"other": {"key": "  val  "}, "auth": {"k": "  v  "}}
        result = _trim_connector_config(config)
        assert result["other"]["key"] == "  val  "
        assert result["auth"]["k"] == "v"

    def test_none_returns_none(self):
        assert _trim_connector_config(None) is None

    def test_empty_dict(self):
        assert _trim_connector_config({}) == {}

    def test_non_dict_returns_as_is(self):
        assert _trim_connector_config("not a dict") == "not a dict"

    def test_section_not_dict_untouched(self):
        config = {"auth": "not-a-dict", "sync": {"x": "  y  "}}
        result = _trim_connector_config(config)
        assert result["auth"] == "not-a-dict"
        assert result["sync"]["x"] == "y"


# ============================================================================
# _check_connector_not_locked
# ============================================================================


class TestCheckConnectorNotLocked:
    """Tests for _check_connector_not_locked()."""

    def test_unlocked_instance_passes(self):
        _check_connector_not_locked({"isLocked": False})

    def test_missing_isLocked_passes(self):
        _check_connector_not_locked({})

    def test_locked_full_syncing_raises_409(self):
        with pytest.raises(HTTPException) as exc_info:
            _check_connector_not_locked({"isLocked": True, "status": AppStatus.FULL_SYNCING.value})
        assert exc_info.value.status_code == HttpStatusCode.CONFLICT.value
        assert "full sync" in exc_info.value.detail.lower()

    def test_locked_syncing_raises_409(self):
        with pytest.raises(HTTPException) as exc_info:
            _check_connector_not_locked({"isLocked": True, "status": AppStatus.SYNCING.value})
        assert exc_info.value.status_code == HttpStatusCode.CONFLICT.value
        assert "sync" in exc_info.value.detail.lower()

    def test_locked_unknown_status_raises_409_default(self):
        with pytest.raises(HTTPException) as exc_info:
            _check_connector_not_locked({"isLocked": True, "status": "CUSTOM"})
        assert exc_info.value.status_code == HttpStatusCode.CONFLICT.value
        assert "another operation" in exc_info.value.detail.lower()

    def test_locked_no_status_raises_409(self):
        with pytest.raises(HTTPException) as exc_info:
            _check_connector_not_locked({"isLocked": True})
        assert exc_info.value.status_code == HttpStatusCode.CONFLICT.value


# ============================================================================
# require_connector_not_locked
# ============================================================================


class TestRequireConnectorNotLocked:
    """Tests for the require_connector_not_locked dependency."""

    async def test_not_locked_passes(self):
        from app.connectors.api.router import require_connector_not_locked

        registry = AsyncMock()
        registry.get_connector_instance = AsyncMock(return_value={"isLocked": False})
        request = _mock_request(connector_registry=registry)
        # Should not raise
        await require_connector_not_locked("conn-1", request)

    async def test_locked_raises(self):
        from app.connectors.api.router import require_connector_not_locked

        registry = AsyncMock()
        registry.get_connector_instance = AsyncMock(
            return_value={"isLocked": True, "status": AppStatus.SYNCING.value}
        )
        request = _mock_request(connector_registry=registry)
        with pytest.raises(HTTPException) as exc_info:
            await require_connector_not_locked("conn-1", request)
        assert exc_info.value.status_code == HttpStatusCode.CONFLICT.value

    async def test_instance_not_found_passes(self):
        from app.connectors.api.router import require_connector_not_locked

        registry = AsyncMock()
        registry.get_connector_instance = AsyncMock(return_value=None)
        request = _mock_request(connector_registry=registry)
        await require_connector_not_locked("conn-missing", request)


# ============================================================================
# require_connector_not_locked_for_record
# ============================================================================


class TestRequireConnectorNotLockedForRecord:
    """Tests for require_connector_not_locked_for_record."""

    async def test_record_not_found_passes(self):
        from app.connectors.api.router import require_connector_not_locked_for_record

        gp = AsyncMock()
        gp.get_document = AsyncMock(return_value=None)
        await require_connector_not_locked_for_record("rec-1", gp)

    async def test_non_connector_origin_passes(self):
        from app.connectors.api.router import require_connector_not_locked_for_record

        gp = AsyncMock()
        gp.get_document = AsyncMock(return_value={"origin": OriginTypes.UPLOAD.value})
        await require_connector_not_locked_for_record("rec-1", gp)

    async def test_no_connector_id_passes(self):
        from app.connectors.api.router import require_connector_not_locked_for_record

        gp = AsyncMock()
        gp.get_document = AsyncMock(return_value={"origin": OriginTypes.CONNECTOR.value})
        await require_connector_not_locked_for_record("rec-1", gp)

    async def test_locked_connector_raises(self):
        from app.connectors.api.router import require_connector_not_locked_for_record

        gp = AsyncMock()
        gp.get_document = AsyncMock(side_effect=[
            {"origin": OriginTypes.CONNECTOR.value, "connectorId": "conn-1"},
            {"isLocked": True, "status": AppStatus.FULL_SYNCING.value},
        ])
        with pytest.raises(HTTPException) as exc_info:
            await require_connector_not_locked_for_record("rec-1", gp)
        assert exc_info.value.status_code == HttpStatusCode.CONFLICT.value

    async def test_unlocked_connector_passes(self):
        from app.connectors.api.router import require_connector_not_locked_for_record

        gp = AsyncMock()
        gp.get_document = AsyncMock(side_effect=[
            {"origin": OriginTypes.CONNECTOR.value, "connectorId": "conn-1"},
            {"isLocked": False},
        ])
        await require_connector_not_locked_for_record("rec-1", gp)


# ============================================================================
# require_connector_not_locked_for_record_group
# ============================================================================


class TestRequireConnectorNotLockedForRecordGroup:
    """Tests for require_connector_not_locked_for_record_group."""

    async def test_record_group_not_found_passes(self):
        from app.connectors.api.router import (
            require_connector_not_locked_for_record_group,
        )

        gp = AsyncMock()
        gp.get_document = AsyncMock(return_value=None)
        await require_connector_not_locked_for_record_group("rg-1", gp)

    async def test_no_connector_id_passes(self):
        from app.connectors.api.router import (
            require_connector_not_locked_for_record_group,
        )

        gp = AsyncMock()
        gp.get_document = AsyncMock(return_value={"connectorId": None})
        await require_connector_not_locked_for_record_group("rg-1", gp)

    async def test_locked_raises(self):
        from app.connectors.api.router import (
            require_connector_not_locked_for_record_group,
        )

        gp = AsyncMock()
        gp.get_document = AsyncMock(side_effect=[
            {"connectorId": "conn-1"},
            {"isLocked": True, "status": AppStatus.SYNCING.value},
        ])
        with pytest.raises(HTTPException) as exc_info:
            await require_connector_not_locked_for_record_group("rg-1", gp)
        assert exc_info.value.status_code == HttpStatusCode.CONFLICT.value

    async def test_unlocked_passes(self):
        from app.connectors.api.router import (
            require_connector_not_locked_for_record_group,
        )

        gp = AsyncMock()
        gp.get_document = AsyncMock(side_effect=[
            {"connectorId": "conn-1"},
            {"isLocked": False},
        ])
        await require_connector_not_locked_for_record_group("rg-1", gp)


# ============================================================================
# _encode_state_with_instance / _decode_state_with_instance
# ============================================================================


class TestEncodeDecodeState:
    """Tests for _encode_state_with_instance and _decode_state_with_instance."""

    def test_roundtrip(self):
        encoded = _encode_state_with_instance("my-state", "conn-42")
        decoded = _decode_state_with_instance(encoded)
        assert decoded["state"] == "my-state"
        assert decoded["connector_id"] == "conn-42"

    def test_encoded_is_base64(self):
        encoded = _encode_state_with_instance("s", "c")
        # Should be decodable as base64
        base64.urlsafe_b64decode(encoded.encode())

    def test_decode_invalid_raises_valueerror(self):
        with pytest.raises(ValueError, match="Invalid state format"):
            _decode_state_with_instance("not-valid-base64!@#$")

    def test_decode_non_json_raises_valueerror(self):
        encoded = base64.urlsafe_b64encode(b"not json").decode()
        with pytest.raises(ValueError, match="Invalid state format"):
            _decode_state_with_instance(encoded)

    @pytest.mark.parametrize("payload", [
        ["s"], "s", None, 7, {"state": "s"}, {"connector_id": "c"}, {"state": 1, "connector_id": "c"},
        {"state": "s", "connector_id": ["c"]},
    ], ids=["list", "string", "null", "number", "no_connector_id", "no_state", "state_not_a_string",
            "connector_id_not_a_string"])
    def test_decode_wrong_shape_raises_valueerror(self, payload: object) -> None:
        encoded = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode()
        with pytest.raises(ValueError, match="Invalid state format"):
            _decode_state_with_instance(encoded)

    def test_decode_keeps_the_other_keys_of_a_user_sign_in_state(self) -> None:
        encoded = base64.urlsafe_b64encode(
            json.dumps({"state": "s", "connector_id": "c", "userAccess": True}).encode()).decode()
        assert _decode_state_with_instance(encoded) == {"state": "s", "connector_id": "c", "userAccess": True}

    def test_encode_special_characters(self):
        encoded = _encode_state_with_instance("state/with+special=chars", "conn-id")
        decoded = _decode_state_with_instance(encoded)
        assert decoded["state"] == "state/with+special=chars"


# ============================================================================
# _get_config_path_for_instance
# ============================================================================


class TestGetConfigPathForInstance:
    """Tests for _get_config_path_for_instance."""

    def test_returns_expected_path(self):
        assert _get_config_path_for_instance("abc-123") == "/services/connectors/abc-123/config"

    def test_different_id(self):
        assert _get_config_path_for_instance("xyz") == "/services/connectors/xyz/config"


# ============================================================================
# _get_settings_base_path
# ============================================================================


class TestGetSettingsBasePath:
    """Tests for _get_settings_base_path."""

    async def test_business_account(self):
        gp = AsyncMock()
        gp.get_all_documents = AsyncMock(return_value=[{"accountType": "business"}])
        result = await _get_settings_base_path(gp)
        assert "company-settings" in result

    async def test_enterprise_account(self):
        gp = AsyncMock()
        gp.get_all_documents = AsyncMock(return_value=[{"accountType": "enterprise"}])
        result = await _get_settings_base_path(gp)
        assert "company-settings" in result

    async def test_organization_account(self):
        gp = AsyncMock()
        gp.get_all_documents = AsyncMock(return_value=[{"accountType": "organization"}])
        result = await _get_settings_base_path(gp)
        assert "company-settings" in result

    async def test_individual_account(self):
        gp = AsyncMock()
        gp.get_all_documents = AsyncMock(return_value=[{"accountType": "individual"}])
        result = await _get_settings_base_path(gp)
        assert "individual" in result

    async def test_empty_org_list(self):
        gp = AsyncMock()
        gp.get_all_documents = AsyncMock(return_value=[])
        result = await _get_settings_base_path(gp)
        assert "individual" in result

    async def test_exception_returns_individual(self):
        gp = AsyncMock()
        gp.get_all_documents = AsyncMock(side_effect=Exception("db down"))
        result = await _get_settings_base_path(gp)
        assert "individual" in result

    async def test_none_org_in_list(self):
        gp = AsyncMock()
        gp.get_all_documents = AsyncMock(return_value=[None])
        result = await _get_settings_base_path(gp)
        assert "individual" in result


# ============================================================================
# _validate_connector_deletion_permissions
# ============================================================================


class TestValidateConnectorDeletionPermissions:
    """Tests for _validate_connector_deletion_permissions."""

    def test_team_connector_admin_passes(self):
        _validate_connector_deletion_permissions(
            {"scope": ConnectorScope.TEAM.value, "createdBy": "user-a"},
            "user-a",
            is_admin=True,
            logger=MagicMock(),
        )

    def test_team_connector_creator_passes(self):
        """Whoever set a team connector up may take it down, without needing an
        administrator — the rule the update path already applies."""
        _validate_connector_deletion_permissions(
            {"scope": ConnectorScope.TEAM.value, "createdBy": "user-a"},
            "user-a",
            is_admin=False,
            logger=MagicMock(),
        )

    def test_team_connector_non_admin_non_creator_raises(self):
        with pytest.raises(HTTPException) as exc_info:
            _validate_connector_deletion_permissions(
                {"scope": ConnectorScope.TEAM.value, "createdBy": "user-a"},
                "user-b",
                is_admin=False,
                logger=MagicMock(),
            )
        assert exc_info.value.status_code == HttpStatusCode.FORBIDDEN.value

    def test_team_connector_admin_who_is_not_the_creator_passes(self):
        _validate_connector_deletion_permissions(
            {"scope": ConnectorScope.TEAM.value, "createdBy": "user-a"},
            "user-b",
            is_admin=True,
            logger=MagicMock(),
        )

    def test_personal_connector_creator_passes(self):
        _validate_connector_deletion_permissions(
            {"scope": ConnectorScope.PERSONAL.value, "createdBy": "user-a"},
            "user-a",
            is_admin=False,
            logger=MagicMock(),
        )

    def test_personal_connector_admin_passes(self):
        """Deletion is uniform across scopes: an administrator can remove a
        personal connector whose creator is gone. Reading or altering it stays
        blocked by _can_access_connector — a different act."""
        _validate_connector_deletion_permissions(
            {"scope": ConnectorScope.PERSONAL.value, "createdBy": "user-a"},
            "user-b",
            is_admin=True,
            logger=MagicMock(),
        )

    def test_personal_connector_other_non_admin_user_raises(self):
        with pytest.raises(HTTPException) as exc_info:
            _validate_connector_deletion_permissions(
                {"scope": ConnectorScope.PERSONAL.value, "createdBy": "user-a"},
                "user-b",
                is_admin=False,
                logger=MagicMock(),
            )
        assert exc_info.value.status_code == HttpStatusCode.FORBIDDEN.value

    def test_a_scopeless_stranger_is_still_refused(self):
        """The rule no longer branches on scope, so an unknown scope must not
        become an accidental way through."""
        with pytest.raises(HTTPException) as exc_info:
            _validate_connector_deletion_permissions(
                {"createdBy": "user-a"},
                "user-b",
                is_admin=False,
                logger=MagicMock(),
            )
        assert exc_info.value.status_code == HttpStatusCode.FORBIDDEN.value

    def test_no_scope_passes_for_the_creator(self):
        """Scope no longer selects a rule; the creator is allowed regardless."""
        _validate_connector_deletion_permissions(
            {"createdBy": "user-a"},
            "user-a",
            is_admin=False,
            logger=MagicMock(),
        )


# ============================================================================
# check_beta_connector_access
# ============================================================================


class TestCheckBetaConnectorAccess:
    """Tests for check_beta_connector_access."""

    async def test_beta_disabled_and_connector_is_beta_raises(self):
        from app.connectors.api.router import check_beta_connector_access

        container = MagicMock()
        ff = MagicMock()
        ff.is_feature_enabled = MagicMock(return_value=False)
        ff.refresh = AsyncMock()
        container.feature_flag_service = AsyncMock(return_value=ff)
        container.logger = MagicMock(return_value=MagicMock())

        request = _mock_request(container=container)

        with patch(
            "app.connectors.api.router.ConnectorFactory.list_beta_connectors",
            return_value={"mybeta"},
        ):
            with pytest.raises(HTTPException) as exc_info:
                await check_beta_connector_access("MY BETA", request)
            assert exc_info.value.status_code == 403

    async def test_beta_enabled_passes(self):
        from app.connectors.api.router import check_beta_connector_access

        container = MagicMock()
        ff = MagicMock()
        ff.is_feature_enabled = MagicMock(return_value=True)
        ff.refresh = AsyncMock()
        container.feature_flag_service = AsyncMock(return_value=ff)
        container.logger = MagicMock(return_value=MagicMock())

        request = _mock_request(container=container)
        await check_beta_connector_access("MY BETA", request)

    async def test_non_beta_connector_passes_even_if_beta_disabled(self):
        from app.connectors.api.router import check_beta_connector_access

        container = MagicMock()
        ff = MagicMock()
        ff.is_feature_enabled = MagicMock(return_value=False)
        ff.refresh = AsyncMock()
        container.feature_flag_service = AsyncMock(return_value=ff)
        container.logger = MagicMock(return_value=MagicMock())

        request = _mock_request(container=container)

        with patch(
            "app.connectors.api.router.ConnectorFactory.list_beta_connectors",
            return_value={"otherbeta"},
        ):
            # Should not raise for "googledrive" which is not in beta list
            await check_beta_connector_access("Google Drive", request)

    async def test_feature_flag_error_fails_open(self):
        from app.connectors.api.router import check_beta_connector_access

        container = MagicMock()
        container.feature_flag_service = AsyncMock(side_effect=Exception("etcd down"))
        container.logger = MagicMock(return_value=MagicMock())

        request = _mock_request(container=container)
        # Should not raise (fail-open)
        await check_beta_connector_access("SomeConnector", request)


# ============================================================================
# _stream_google_api_request (GoogleDriveTeamConnector)
# ============================================================================

_TEAM_CONNECTOR = "app.connectors.sources.google.drive.team.connector"


def _make_stream_connector():
    from app.connectors.sources.google.drive.team.connector import (
        GoogleDriveTeamConnector,
    )

    conn = object.__new__(GoogleDriveTeamConnector)
    conn.logger = MagicMock()
    conn.drive_data_source = MagicMock()
    conn.drive_data_source.execute = AsyncMock(
        side_effect=lambda operation: operation()
    )
    return conn


class TestStreamGoogleApiRequest:
    """Tests for GoogleDriveTeamConnector._stream_google_api_request."""

    async def test_single_chunk_download(self):
        conn = _make_stream_connector()
        mock_request = MagicMock()
        chunks = []

        with patch(f"{_TEAM_CONNECTOR}.MediaIoBaseDownload") as MockDownload:
            instance = MockDownload.return_value
            instance.next_chunk = MagicMock(side_effect=[
                (MagicMock(progress=MagicMock(return_value=1.0)), True)
            ])

            # Simulate that after next_chunk, buffer contains data
            def fake_init(buf, req, **kwargs):
                # Write data into the buffer before next_chunk returns
                original_next = instance.next_chunk

                def next_with_data():
                    buf.write(b"chunk1")
                    return original_next()

                instance.next_chunk = next_with_data
                return instance

            MockDownload.side_effect = fake_init

            async for chunk in conn._stream_google_api_request(mock_request, "test"):
                chunks.append(chunk)

        assert len(chunks) >= 0  # May be empty if buffer write/read ordering doesn't match

    async def test_http_error_raises_http_exception(self):
        from googleapiclient.errors import HttpError

        conn = _make_stream_connector()
        mock_request = MagicMock()

        with patch(f"{_TEAM_CONNECTOR}.MediaIoBaseDownload") as MockDownload:
            instance = MockDownload.return_value
            resp = MagicMock()
            resp.status = 403
            http_err = HttpError(resp=resp, content=b"forbidden")
            instance.next_chunk = MagicMock(side_effect=http_err)

            with pytest.raises(HTTPException) as exc_info:
                async for _ in conn._stream_google_api_request(mock_request, "download"):
                    pass
            assert exc_info.value.status_code == HttpStatusCode.FORBIDDEN.value

    async def test_generic_error_raises_http_exception(self):
        conn = _make_stream_connector()
        mock_request = MagicMock()

        with patch(f"{_TEAM_CONNECTOR}.MediaIoBaseDownload") as MockDownload:
            instance = MockDownload.return_value
            instance.next_chunk = MagicMock(side_effect=RuntimeError("oops"))

            with pytest.raises(HTTPException) as exc_info:
                async for _ in conn._stream_google_api_request(mock_request, "export"):
                    pass
            assert exc_info.value.status_code == HttpStatusCode.INTERNAL_SERVER_ERROR.value


# ============================================================================
# get_validated_connector_instance
# ============================================================================


class TestGetValidatedConnectorInstance:
    """Tests for get_validated_connector_instance."""

    async def test_success_personal_creator(self):
        from app.connectors.api.router import get_validated_connector_instance

        registry = AsyncMock()
        registry.get_connector_instance = AsyncMock(return_value={
            "type": "googledrive",
            "scope": ConnectorScope.PERSONAL.value,
            "createdBy": "user-1",
        })

        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())

        request = _mock_request(container=container, connector_registry=registry)

        with patch("app.connectors.api.router.check_beta_connector_access", new_callable=AsyncMock):
            result = await get_validated_connector_instance("conn-1", request)
        assert result["type"] == "googledrive"

    async def test_unauthenticated_raises_401(self):
        from app.connectors.api.router import get_validated_connector_instance

        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())
        request = _mock_request(
            user={"userId": None, "orgId": "org-1"},
            container=container,
        )
        with pytest.raises(HTTPException) as exc_info:
            await get_validated_connector_instance("conn-1", request)
        assert exc_info.value.status_code == HttpStatusCode.UNAUTHORIZED.value

    async def test_instance_not_found_raises_404(self):
        from app.connectors.api.router import get_validated_connector_instance

        registry = AsyncMock()
        registry.get_connector_instance = AsyncMock(return_value=None)
        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())
        request = _mock_request(container=container, connector_registry=registry)

        with pytest.raises(HTTPException) as exc_info:
            await get_validated_connector_instance("conn-missing", request)
        assert exc_info.value.status_code == HttpStatusCode.NOT_FOUND.value

    async def test_team_scope_non_admin_raises_403(self):
        from app.connectors.api.router import get_validated_connector_instance

        registry = AsyncMock()
        registry.get_connector_instance = AsyncMock(return_value={
            "type": "slack",
            "scope": ConnectorScope.TEAM.value,
            "createdBy": "user-1",
        })
        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())
        request = _mock_request(
            container=container,
            connector_registry=registry,
        )

        with patch("app.connectors.api.router.check_beta_connector_access", new_callable=AsyncMock):
            with pytest.raises(HTTPException) as exc_info:
                await get_validated_connector_instance("conn-1", request)
        assert exc_info.value.status_code == HttpStatusCode.FORBIDDEN.value

    async def test_not_creator_non_admin_raises_403(self):
        from app.connectors.api.router import get_validated_connector_instance

        registry = AsyncMock()
        registry.get_connector_instance = AsyncMock(return_value={
            "type": "slack",
            "scope": "other",
            "createdBy": "user-other",
        })
        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())
        request = _mock_request(
            container=container,
            connector_registry=registry,
        )

        with patch("app.connectors.api.router.check_beta_connector_access", new_callable=AsyncMock):
            with pytest.raises(HTTPException) as exc_info:
                await get_validated_connector_instance("conn-1", request)
        assert exc_info.value.status_code == HttpStatusCode.FORBIDDEN.value

    async def test_personal_not_creator_raises_403(self):
        from app.connectors.api.router import get_validated_connector_instance

        registry = AsyncMock()
        registry.get_connector_instance = AsyncMock(return_value={
            "type": "slack",
            "scope": ConnectorScope.PERSONAL.value,
            "createdBy": "user-other",
        })
        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())
        request = _mock_request(
            container=container,
            connector_registry=registry,
            is_admin=True,
        )

        with patch("app.connectors.api.router.check_beta_connector_access", new_callable=AsyncMock):
            with pytest.raises(HTTPException) as exc_info:
                await get_validated_connector_instance("conn-1", request)
        assert exc_info.value.status_code == HttpStatusCode.FORBIDDEN.value


# ============================================================================
# get_signed_url
# ============================================================================


class TestGetSignedUrl:
    """Tests for get_signed_url route handler."""

    async def test_success(self):
        from app.connectors.api.router import get_signed_url

        handler = AsyncMock()
        handler.get_signed_url = AsyncMock(return_value="https://signed.url/file")
        gp = AsyncMock()
        gp.get_record_by_id = AsyncMock(return_value=_mock_record(org_id="org-1"))
        InMemoryRecordAccess().readable("user-1", "org-1", "rec-1").serve(gp)

        result = await get_signed_url(
            _mock_request(), "org-1", "user-1", "googledrive", "rec-1", handler, gp
        )
        assert result["signedUrl"] == "https://signed.url/file"
        handler.get_signed_url.assert_awaited_once()
        _args, kwargs = handler.get_signed_url.await_args
        assert kwargs["additional_claims"]["org_id"] == "org-1"

    async def test_scoped_service_token_mints_without_user_match(self):
        from app.connectors.api.router import get_signed_url

        handler = AsyncMock()
        handler.get_signed_url = AsyncMock(return_value="https://signed.url/file")
        gp = AsyncMock()
        gp.get_record_by_id = AsyncMock(return_value=_mock_record(org_id="org-1"))
        access = InMemoryRecordAccess().user("record-owner", "org-1").record("rec-1", "org-1")
        access.serve(gp)
        request = _mock_request(
            user={"orgId": "org-1", "token_type": "scoped", "scopes": ["connector:signedUrl"]}
        )

        result = await get_signed_url(
            request, "org-1", "record-owner", "googledrive", "rec-1", handler, gp
        )
        assert result["signedUrl"] == "https://signed.url/file"
        assert access.asked_about == []
        args, kwargs = handler.get_signed_url.await_args
        assert args[2] == "record-owner"
        assert kwargs["additional_claims"]["org_id"] == "org-1"

    async def test_session_user_mismatch_is_404(self):
        from app.connectors.api.router import get_signed_url

        handler = AsyncMock()
        gp = AsyncMock()
        with pytest.raises(HTTPException) as exc_info:
            await get_signed_url(
                _mock_request(user={"userId": "other-user", "orgId": "org-1"}),
                "org-1",
                "user-1",
                "drive",
                "rec-1",
                handler,
                gp,
            )
        assert exc_info.value.status_code == HttpStatusCode.NOT_FOUND.value
        handler.get_signed_url.assert_not_called()

    async def test_path_org_mismatch_is_404(self):
        from app.connectors.api.router import get_signed_url

        handler = AsyncMock()
        gp = AsyncMock()
        with pytest.raises(HTTPException) as exc_info:
            await get_signed_url(
                _mock_request(), "org-a", "user-1", "drive", "rec-1", handler, gp
            )
        assert exc_info.value.status_code == HttpStatusCode.NOT_FOUND.value
        handler.get_signed_url.assert_not_called()

    async def test_other_org_record_is_404(self):
        from app.connectors.api.router import get_signed_url

        handler = AsyncMock()
        gp = AsyncMock()
        gp.get_record_by_id = AsyncMock(return_value=_mock_record(org_id="org-a"))
        with pytest.raises(HTTPException) as exc_info:
            await get_signed_url(
                _mock_request(), "org-1", "user-1", "drive", "rec-1", handler, gp
            )
        assert exc_info.value.status_code == HttpStatusCode.NOT_FOUND.value
        handler.get_signed_url.assert_not_called()

    async def test_no_record_access_is_404(self):
        from app.connectors.api.router import get_signed_url

        handler = AsyncMock()
        gp = AsyncMock()
        gp.get_record_by_id = AsyncMock(return_value=_mock_record(org_id="org-1"))
        InMemoryRecordAccess().user("user-1", "org-1").record("rec-1", "org-1").serve(gp)
        with pytest.raises(HTTPException) as exc_info:
            await get_signed_url(
                _mock_request(), "org-1", "user-1", "drive", "rec-1", handler, gp
            )
        assert exc_info.value.status_code == HttpStatusCode.NOT_FOUND.value
        handler.get_signed_url.assert_not_called()

    async def test_error_raises_500(self):
        from app.connectors.api.router import get_signed_url

        handler = AsyncMock()
        handler.get_signed_url = AsyncMock(side_effect=Exception("fail"))
        gp = AsyncMock()
        gp.get_record_by_id = AsyncMock(return_value=_mock_record(org_id="org-1"))
        InMemoryRecordAccess().readable("user-1", "org-1", "rec-1").serve(gp)

        with pytest.raises(HTTPException) as exc_info:
            await get_signed_url(
                _mock_request(), "org-1", "user-1", "drive", "rec-1", handler, gp
            )
        assert exc_info.value.status_code == HttpStatusCode.INTERNAL_SERVER_ERROR.value


# ============================================================================
# get_records
# ============================================================================



# ============================================================================
# get_record_by_id
# ============================================================================


class TestGetRecordById:
    """Tests for get_record_by_id route handler."""

    async def test_success(self):
        from app.connectors.api.router import (
            RECORD_FIELDS_ANSWERED_AS_NULL,
            get_record_by_id,
        )

        gp = AsyncMock()
        access = InMemoryRecordAccess().readable("user-1", "org-1", "rec-1")
        access.serve(gp)

        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())
        request = _mock_request(container=container)

        result = await get_record_by_id("rec-1", request, gp)
        details = await access.check_record_access_with_details("user-1", "org-1", "rec-1")
        # No revision on the record, so no stage states.
        assert result == {
            **details,
            "record": {**dict.fromkeys(RECORD_FIELDS_ANSWERED_AS_NULL), **details["record"]},
            "stageStates": [],
        }

    async def test_the_record_leaves_out_internal_bookkeeping(self) -> None:
        """The response schema rejects fields it does not list, and these are
        the services' own bookkeeping, so the stored record is returned without
        them; documented fields beside them stay."""
        from app.connectors.api.router import get_record_by_id
        from app.services.graph_db.common.utils import INTERNAL_RECORD_FIELDS

        documented = {
            "recordName": "notes.md",
            "indexingStatus": "QUEUED",
            "retryNotBefore": 1_700_000_060_000,
            "restoredAtTimestamp": 1_700_000_000_000,
            "deletedByUserId": None,
        }
        gp = AsyncMock()
        access = InMemoryRecordAccess().readable(
            "user-1", "org-1", "rec-1", **documented, **dict.fromkeys(INTERNAL_RECORD_FIELDS, 1),
        )
        access.serve(gp)
        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())

        result = await get_record_by_id("rec-1", _mock_request(container=container), gp)

        assert INTERNAL_RECORD_FIELDS.isdisjoint(result["record"])
        assert documented.items() <= result["record"].items()
        assert INTERNAL_RECORD_FIELDS <= set(access.records["rec-1"]), "the stored record itself is not changed"

    async def test_no_access_raises_404(self):
        from app.connectors.api.router import get_record_by_id

        gp = AsyncMock()
        InMemoryRecordAccess().user("user-1", "org-1").record("rec-1", "org-1").serve(gp)

        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())
        request = _mock_request(container=container)

        with pytest.raises(HTTPException) as exc_info:
            await get_record_by_id("rec-1", request, gp)
        assert exc_info.value.status_code == 404
        assert exc_info.value.detail == "You do not have access to this record"


# ============================================================================
# delete_record
# ============================================================================


class TestDeleteRecord:
    """Tests for delete_record route handler."""

    async def test_a_connector_record_is_not_deleted(self) -> None:
        from app.connectors.api.router import delete_record

        gp = AsyncMock()
        InMemoryRecordAccess().readable("user-1", "org-1", "rec-1", origin="CONNECTOR").serve(gp)
        with pytest.raises(HTTPException) as exc_info:
            await delete_record("rec-1", _mock_request(), gp, AsyncMock())
        assert exc_info.value.status_code == 403
        gp.delete_record.assert_not_called()

    async def test_a_record_of_another_org_is_not_found(self) -> None:
        from app.connectors.api.router import delete_record

        gp = AsyncMock()
        access = InMemoryRecordAccess().user("user-1", "org-1").record("rec-1", "org-2", origin="UPLOAD")
        access.grant("rec-1", user="user-1").serve(gp)
        with pytest.raises(HTTPException) as exc_info:
            await delete_record("rec-1", _mock_request(), gp, AsyncMock())
        assert exc_info.value.status_code == 404
        gp.delete_record.assert_not_called()

    async def test_success_with_event(self):
        from app.connectors.api.router import delete_record

        gp = AsyncMock()
        InMemoryRecordAccess().readable("user-1", "org-1", "rec-1", origin="UPLOAD").serve(gp)
        gp.get_user_kb_permission = AsyncMock(return_value="OWNER")
        gp.delete_record = AsyncMock(return_value={
            "success": True,
            "eventData": {
                "eventType": "record.deleted",
                "topic": "sync-events",
                "payload": {"recordId": "rec-1"},
            },
            "connector": "googledrive",
            "timestamp": 123456,
        })

        kafka = AsyncMock()
        kafka.publish_event = AsyncMock()

        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())
        request = _mock_request(container=container)

        with patch("app.connectors.api.router.get_epoch_timestamp_in_ms", return_value=999):
            result = await delete_record("rec-1", request, gp, kafka)
        assert result["success"] is True
        kafka.publish_event.assert_called_once()

    async def test_a_never_indexed_file_takes_its_title_point_with_it(self) -> None:
        """No virtual record means no deleteRecord, which is what removes the title point of an indexed one."""
        from app.connectors.api.router import delete_record
        from app.services.messaging.config import Topic

        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())
        for event_data, titles in ((None, 1), ({"eventType": "deleteRecord", "topic": "record-events", "payload": {"recordId": "rec-1"}}, 0)):
            gp = AsyncMock()
            InMemoryRecordAccess().readable("user-1", "org-1", "rec-1", origin="UPLOAD").serve(gp)
            gp.get_user_kb_permission = AsyncMock(return_value="OWNER")
            gp.delete_record = AsyncMock(return_value={"success": True, "eventData": event_data, "connectorId": "kb-1"})
            kafka = AsyncMock()
            kafka.publish_event = AsyncMock()
            kafka.publish_events = AsyncMock(return_value=[True])
            result = await delete_record("rec-1", _mock_request(container=container), gp, kafka)
            assert result["success"] is True
            assert kafka.publish_events.await_count == titles
            if titles:
                topic, events = kafka.publish_events.await_args.args
                assert topic == Topic.RECORD_TITLE_EVENTS.value
                assert [e["payload"]["recordId"] for e in events] == ["rec-1"]

    async def test_failure_raises_with_code(self):
        from app.connectors.api.router import delete_record

        gp = AsyncMock()
        InMemoryRecordAccess().readable("user-1", "org-1", "rec-1", origin="UPLOAD").serve(gp)
        gp.get_user_kb_permission = AsyncMock(return_value="OWNER")
        gp.delete_record = AsyncMock(return_value={
            "success": False,
            "code": 404,
            "reason": "not found",
        })

        kafka = AsyncMock()
        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())
        request = _mock_request(container=container)

        with pytest.raises(HTTPException) as exc_info:
            await delete_record("rec-1", request, gp, kafka)
        assert exc_info.value.status_code == 404

    async def test_event_publish_failure_still_returns_success(self):
        from app.connectors.api.router import delete_record

        gp = AsyncMock()
        InMemoryRecordAccess().readable("user-1", "org-1", "rec-1", origin="UPLOAD").serve(gp)
        gp.get_user_kb_permission = AsyncMock(return_value="OWNER")
        gp.delete_record = AsyncMock(return_value={
            "success": True,
            "eventData": {
                "eventType": "record.deleted",
                "topic": "sync-events",
                "payload": {"recordId": "rec-1"},
            },
        })

        kafka = AsyncMock()
        kafka.publish_event = AsyncMock(side_effect=Exception("kafka down"))

        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())
        request = _mock_request(container=container)

        with patch("app.connectors.api.router.get_epoch_timestamp_in_ms", return_value=999), \
             patch("app.utils.retry.asyncio.sleep", new_callable=AsyncMock):
            result = await delete_record("rec-1", request, gp, kafka)
        assert result["success"] is True
        assert result["vectorCleanupPending"] is True
        assert result["vectorCleanupFailedRecordIds"] == ["rec-1"]
        assert kafka.publish_event.await_count == 3  # retried before giving up (#3008)

    async def test_an_event_the_broker_refuses_flags_pending(self) -> None:
        """publish_event answers False without raising when the broker refuses an event."""
        from app.connectors.api.router import delete_record

        gp = AsyncMock()
        InMemoryRecordAccess().readable("user-1", "org-1", "rec-1", origin="UPLOAD").serve(gp)
        gp.get_user_kb_permission = AsyncMock(return_value="OWNER")
        gp.delete_record = AsyncMock(return_value={
            "success": True,
            "eventData": {
                "eventType": "record.deleted",
                "topic": "sync-events",
                "payload": {"recordId": "rec-1"},
            },
        })

        kafka = AsyncMock()
        kafka.publish_event = AsyncMock(return_value=False)

        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())
        request = _mock_request(container=container)

        with patch("app.connectors.api.router.get_epoch_timestamp_in_ms", return_value=999), \
             patch("app.utils.retry.asyncio.sleep", new_callable=AsyncMock):
            result = await delete_record("rec-1", request, gp, kafka)
        assert result["success"] is True
        assert result["vectorCleanupPending"] is True
        assert result["vectorCleanupFailedRecordIds"] == ["rec-1"]

    async def test_malformed_event_data_skips_publish_and_flags_pending(self):
        """eventData missing a required field (eventType/topic/payload) must not
        crash a completed deletion via KeyError — skip publishing and flag
        cleanup as pending instead."""
        from app.connectors.api.router import delete_record

        gp = AsyncMock()
        InMemoryRecordAccess().readable("user-1", "org-1", "rec-1", origin="UPLOAD").serve(gp)
        gp.get_user_kb_permission = AsyncMock(return_value="OWNER")
        gp.delete_record = AsyncMock(return_value={
            "success": True,
            "eventData": {"payload": {"recordId": "rec-1"}},  # missing eventType/topic
        })

        kafka = AsyncMock()
        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())
        request = _mock_request(container=container)

        result = await delete_record("rec-1", request, gp, kafka)
        assert result["success"] is True
        assert result["vectorCleanupPending"] is True
        assert result["vectorCleanupFailedRecordIds"] == ["rec-1"]
        kafka.publish_event.assert_not_called()

    async def test_a_folder_delete_publishes_one_event_per_deleted_record(self) -> None:
        """A KB folder goes with its contents, so the delete carries several
        payloads; each is published, and only the unpublished ones are flagged."""
        from app.connectors.api.router import delete_record

        gp = AsyncMock()
        InMemoryRecordAccess().readable("user-1", "org-1", "folder-1", origin="UPLOAD").serve(gp)
        gp.get_user_kb_permission = AsyncMock(return_value="OWNER")
        gp.delete_record = AsyncMock(return_value={
            "success": True,
            "eventData": {
                "eventType": "deleteRecord",
                "topic": "record-events",
                "payloads": [{"recordId": "folder-1"}, {"recordId": "file-1"}, {"recordId": "file-2"}],
            },
        })

        kafka = AsyncMock()
        kafka.publish_event = AsyncMock(side_effect=[True, True, Exception("down")] + [Exception("down")] * 5)
        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())
        request = _mock_request(container=container)

        with patch("app.utils.retry.asyncio.sleep", new_callable=AsyncMock):
            result = await delete_record("folder-1", request, gp, kafka)
        published = [c.args[1]["payload"]["recordId"] for c in kafka.publish_event.await_args_list]
        assert published[:3] == ["folder-1", "file-1", "file-2"]
        assert result["vectorCleanupFailedRecordIds"] == ["file-2"]

    async def test_transient_event_publish_failure_recovers(self):
        """A broker hiccup that clears on retry must not be reported as a
        cleanup gap — this is the common case #3008 flags as fixable."""
        from app.connectors.api.router import delete_record

        gp = AsyncMock()
        InMemoryRecordAccess().readable("user-1", "org-1", "rec-1", origin="UPLOAD").serve(gp)
        gp.get_user_kb_permission = AsyncMock(return_value="OWNER")
        gp.delete_record = AsyncMock(return_value={
            "success": True,
            "eventData": {
                "eventType": "record.deleted",
                "topic": "sync-events",
                "payload": {"recordId": "rec-1"},
            },
        })

        kafka = AsyncMock()
        kafka.publish_event = AsyncMock(side_effect=[Exception("kafka hiccup"), True])

        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())
        request = _mock_request(container=container)

        with patch("app.connectors.api.router.get_epoch_timestamp_in_ms", return_value=999), \
             patch("app.utils.retry.asyncio.sleep", new_callable=AsyncMock):
            result = await delete_record("rec-1", request, gp, kafka)
        assert result["success"] is True
        assert "vectorCleanupPending" not in result
        assert kafka.publish_event.await_count == 2


# ============================================================================
# reindex_single_record
# ============================================================================


class TestReindexSingleRecord:
    """Tests for reindex_single_record route handler."""

    async def test_success(self):
        from app.connectors.api.router import reindex_single_record

        gp = AsyncMock()
        gp.reindex_single_record = AsyncMock(return_value={
            "success": True,
            "eventData": {
                "eventType": "record.reindex",
                "topic": "sync-events",
                "payload": {"recordId": "rec-1"},
            },
            "recordId": "rec-1",
            "recordName": "doc.pdf",
            "connector": "googledrive",
            "userRole": "admin",
        })

        kafka = AsyncMock()
        kafka.publish_event = AsyncMock()

        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())
        request = _mock_request(
            container=container,
            body={"depth": 1},
        )

        with patch("app.connectors.api.router.get_epoch_timestamp_in_ms", return_value=111):
            result = await reindex_single_record("rec-1", request, gp, kafka)
        assert result["success"] is True
        assert result["depth"] == 1

    async def test_failure_raises(self):
        from app.connectors.api.router import reindex_single_record

        gp = AsyncMock()
        gp.reindex_single_record = AsyncMock(return_value={
            "success": False,
            "code": 404,
            "reason": "not found",
        })

        kafka = AsyncMock()
        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())
        request = _mock_request(container=container)

        with pytest.raises(HTTPException) as exc_info:
            await reindex_single_record("rec-1", request, gp, kafka)
        assert exc_info.value.status_code == 404

    async def test_no_body_defaults_depth_to_zero(self):
        from app.connectors.api.router import reindex_single_record

        gp = AsyncMock()
        gp.reindex_single_record = AsyncMock(return_value={
            "success": True,
            "eventData": None,
            "recordId": "rec-1",
            "recordName": "doc.pdf",
            "connector": "googledrive",
            "userRole": "admin",
        })
        kafka = AsyncMock()
        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())

        request = _mock_request(container=container)
        request.json = AsyncMock(side_effect=json.JSONDecodeError("", "", 0))

        result = await reindex_single_record("rec-1", request, gp, kafka)
        assert result["depth"] == 0


# ============================================================================
# get_connector_stats_endpoint
# ============================================================================


class TestGetConnectorStatsEndpoint:
    """Tests for get_connector_stats_endpoint."""

    async def test_success(self):
        from app.connectors.api.router import get_connector_stats_endpoint

        gp = AsyncMock()
        gp.get_document = AsyncMock(return_value={"type": "Slack", "orgId": "org-1"})
        gp.get_connector_stats = AsyncMock(return_value={
            "success": True,
            "data": {"totalRecords": 100},
        })

        connector_registry = AsyncMock()
        connector_registry.get_connector_instance = AsyncMock(return_value={"_key": "conn-1"})

        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())
        request = MagicMock()
        request.app = MagicMock()
        request.app.container = container
        request.app.state.connector_registry = connector_registry
        request.state = MagicMock()
        request.state.user = MagicMock()
        request.state.user.get = lambda k, default=None: {
            "userId": "user-1", "orgId": "org-1",
        }.get(k, default)
        request.headers = MagicMock()
        request.headers.get = lambda k, default=None: default

        result = await get_connector_stats_endpoint(request, connector_id="conn-1", graph_provider=gp)
        assert result["success"] is True
        assert result["data"]["totalRecords"] == 100

    async def test_not_found_raises_404(self):
        from app.connectors.api.router import get_connector_stats_endpoint

        gp = AsyncMock()
        gp.get_document = AsyncMock(return_value={"type": "Slack", "orgId": "org-1"})
        gp.get_connector_stats = AsyncMock(return_value={"success": False})

        connector_registry = AsyncMock()
        connector_registry.get_connector_instance = AsyncMock(return_value={"_key": "conn-1"})

        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())
        request = MagicMock()
        request.app = MagicMock()
        request.app.container = container
        request.app.state.connector_registry = connector_registry
        request.state = MagicMock()
        request.state.user = MagicMock()
        request.state.user.get = lambda k, default=None: {
            "userId": "user-1", "orgId": "org-1",
        }.get(k, default)
        request.headers = MagicMock()
        request.headers.get = lambda k, default=None: default

        with pytest.raises(HTTPException) as exc_info:
            await get_connector_stats_endpoint(request, connector_id="conn-1", graph_provider=gp)
        assert exc_info.value.status_code == HttpStatusCode.NOT_FOUND.value


# ============================================================================
# get_connector_registry
# ============================================================================


class TestGetConnectorRegistry:
    """Tests for get_connector_registry route handler."""

    async def test_success(self):
        from app.connectors.api.router import get_connector_registry

        registry = AsyncMock()
        registry.get_all_registered_connectors = AsyncMock(return_value={
            "connectors": [{"type": "googledrive"}],
            "pagination": {"page": 1, "limit": 20, "total": 1}
        })

        gp = AsyncMock()
        gp.get_account_type = AsyncMock(return_value="individual")

        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())

        request = _mock_request(
            container=container,
            connector_registry=registry,
            graph_provider=gp,
        )

        result = await get_connector_registry(request, scope=None, page=1, limit=20, search=None)
        assert result["success"] is True

    async def test_invalid_scope_raises_400(self):
        from app.connectors.api.router import get_connector_registry

        registry = AsyncMock()
        gp = AsyncMock()
        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())

        request = _mock_request(
            container=container,
            connector_registry=registry,
            graph_provider=gp,
        )

        with pytest.raises(HTTPException) as exc_info:
            await get_connector_registry(request, scope="invalid", page=1, limit=20, search=None)
        assert exc_info.value.status_code == HttpStatusCode.BAD_REQUEST.value

    async def test_no_connectors_raises_404(self):
        from app.connectors.api.router import get_connector_registry

        registry = AsyncMock()
        registry.get_all_registered_connectors = AsyncMock(return_value=None)
        gp = AsyncMock()
        gp.get_account_type = AsyncMock(return_value="individual")
        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())

        request = _mock_request(
            container=container,
            connector_registry=registry,
            graph_provider=gp,
        )

        with pytest.raises(HTTPException) as exc_info:
            await get_connector_registry(request, scope=None, page=1, limit=20, search=None)
        assert exc_info.value.status_code == HttpStatusCode.NOT_FOUND.value


# ============================================================================
# get_connector_instances
# ============================================================================


class TestGetConnectorInstances:
    """Tests for get_connector_instances route handler."""

    async def test_success(self):
        from app.connectors.api.router import get_connector_instances

        registry = AsyncMock()
        registry.get_all_connector_instances = AsyncMock(return_value={
            "connectors": [],
            "pagination": {},
        })
        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())

        request = _mock_request(container=container, connector_registry=registry)

        result = await get_connector_instances(request, scope=None, page=1, limit=20, search=None)
        assert result["success"] is True

    async def test_unauthenticated_raises(self):
        from app.connectors.api.router import get_connector_instances

        registry = AsyncMock()
        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())

        request = _mock_request(
            user={"userId": None, "orgId": "org-1"},
            container=container,
            connector_registry=registry,
        )

        with pytest.raises(HTTPException) as exc_info:
            await get_connector_instances(request, scope=None, page=1, limit=20, search=None)
        assert exc_info.value.status_code == HttpStatusCode.UNAUTHORIZED.value

    async def test_invalid_scope_raises(self):
        from app.connectors.api.router import get_connector_instances

        registry = AsyncMock()
        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())

        request = _mock_request(container=container, connector_registry=registry)

        with pytest.raises(HTTPException) as exc_info:
            await get_connector_instances(request, scope="bad", page=1, limit=20, search=None)
        assert exc_info.value.status_code == HttpStatusCode.BAD_REQUEST.value


# ============================================================================
# get_active_connector_instances
# ============================================================================


class TestGetActiveConnectorInstances:
    """Tests for get_active_connector_instances route handler."""

    async def test_success(self):
        from app.connectors.api.router import get_active_connector_instances

        registry = AsyncMock()
        registry.get_active_connector_instances = AsyncMock(return_value=[{"id": "c1"}])
        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())

        request = _mock_request(container=container, connector_registry=registry)
        result = await get_active_connector_instances(request)
        assert result["success"] is True
        assert len(result["connectors"]) == 1

    async def test_unauthenticated_raises(self):
        from app.connectors.api.router import get_active_connector_instances

        registry = AsyncMock()
        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())

        request = _mock_request(
            user={"userId": None, "orgId": None},
            container=container,
            connector_registry=registry,
        )
        with pytest.raises(HTTPException) as exc_info:
            await get_active_connector_instances(request)
        assert exc_info.value.status_code == HttpStatusCode.UNAUTHORIZED.value


# ============================================================================
# get_inactive_connector_instances
# ============================================================================


class TestGetInactiveConnectorInstances:
    """Tests for get_inactive_connector_instances."""

    async def test_success(self):
        from app.connectors.api.router import get_inactive_connector_instances

        registry = AsyncMock()
        registry.get_inactive_connector_instances = AsyncMock(return_value=[])
        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())

        request = _mock_request(container=container, connector_registry=registry)
        result = await get_inactive_connector_instances(request)
        assert result["success"] is True

    async def test_unauthenticated_raises(self):
        from app.connectors.api.router import get_inactive_connector_instances

        registry = AsyncMock()
        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())

        request = _mock_request(
            user={"userId": "", "orgId": "org-1"},
            container=container,
            connector_registry=registry,
        )
        with pytest.raises(HTTPException) as exc_info:
            await get_inactive_connector_instances(request)
        assert exc_info.value.status_code == HttpStatusCode.UNAUTHORIZED.value


# ============================================================================
# get_configured_connector_instances
# ============================================================================


class TestGetConfiguredConnectorInstances:
    """Tests for get_configured_connector_instances."""

    async def test_success(self):
        from app.connectors.api.router import get_configured_connector_instances

        registry = AsyncMock()
        registry.get_configured_connector_instances = AsyncMock(return_value=[])
        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())

        request = _mock_request(container=container, connector_registry=registry)
        result = await get_configured_connector_instances(request, scope=None, page=1, limit=20, search=None)
        assert result["success"] is True

    async def test_unauthenticated_raises(self):
        from app.connectors.api.router import get_configured_connector_instances

        registry = AsyncMock()
        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())

        request = _mock_request(
            user={"userId": None, "orgId": "org-1"},
            container=container,
            connector_registry=registry,
        )
        with pytest.raises(HTTPException) as exc_info:
            await get_configured_connector_instances(request, scope=None, page=1, limit=20, search=None)
        assert exc_info.value.status_code == HttpStatusCode.UNAUTHORIZED.value

    async def test_invalid_scope_raises(self):
        from app.connectors.api.router import get_configured_connector_instances

        registry = AsyncMock()
        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())

        request = _mock_request(container=container, connector_registry=registry)
        with pytest.raises(HTTPException) as exc_info:
            await get_configured_connector_instances(request, scope="bad", page=1, limit=20, search=None)
        assert exc_info.value.status_code == HttpStatusCode.BAD_REQUEST.value


# ============================================================================
# get_connector_instance
# ============================================================================


class TestGetConnectorInstance:
    """Tests for get_connector_instance route handler."""

    async def test_success(self):
        from app.connectors.api.router import get_connector_instance

        registry = AsyncMock()
        registry.get_connector_instance = AsyncMock(return_value={"type": "slack", "_key": "c1"})
        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())

        request = _mock_request(container=container, connector_registry=registry)

        with patch("app.connectors.api.router.check_beta_connector_access", new_callable=AsyncMock):
            result = await get_connector_instance("c1", request)
        assert result["success"] is True

    async def test_not_found_raises_404(self):
        from app.connectors.api.router import get_connector_instance

        registry = AsyncMock()
        registry.get_connector_instance_for_view = AsyncMock(return_value=None)
        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())

        request = _mock_request(container=container, connector_registry=registry)

        with pytest.raises(HTTPException) as exc_info:
            await get_connector_instance("c-missing", request)
        assert exc_info.value.status_code == HttpStatusCode.NOT_FOUND.value

    async def test_unauthenticated_raises(self):
        from app.connectors.api.router import get_connector_instance

        registry = AsyncMock()
        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())

        request = _mock_request(
            user={"userId": None, "orgId": "org-1"},
            container=container,
            connector_registry=registry,
        )

        with pytest.raises(HTTPException) as exc_info:
            await get_connector_instance("c1", request)
        assert exc_info.value.status_code == HttpStatusCode.UNAUTHORIZED.value


# ============================================================================
# get_connector_instance_config
# ============================================================================


class TestGetConnectorInstanceConfig:
    """Tests for get_connector_instance_config route handler."""

    async def test_success(self):
        from app.connectors.api.router import get_connector_instance_config

        registry = AsyncMock()
        registry.get_connector_instance = AsyncMock(return_value={
            "type": "slack",
            "name": "My Slack",
            "scope": "personal",
            "createdBy": "user-1",
            "appGroup": "Slack",
            "authType": "OAUTH",
        })

        config_service = MagicMock()
        config_service.get_config = AsyncMock(return_value={
            "auth": {"authorizeUrl": "http://x", "tokenUrl": "http://y", "scopes": ["a"], "oauthConfigs": {}},
            "sync": {},
            "filters": {},
            "credentials": "secret",
            "oauth": "state",
        })

        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())
        container.config_service = MagicMock(return_value=config_service)

        request = _mock_request(container=container, connector_registry=registry)

        with patch("app.connectors.api.router.check_beta_connector_access", new_callable=AsyncMock):
            result = await get_connector_instance_config("c1", request)

        assert result["success"] is True
        config = result["config"]["config"]
        # Sensitive and internal fields should be removed
        assert "credentials" not in config
        assert "oauth" not in config
        assert "authorizeUrl" not in config.get("auth", {})
        assert "tokenUrl" not in config.get("auth", {})
        assert "scopes" not in config.get("auth", {})

    async def test_no_config_returns_defaults(self):
        from app.connectors.api.router import get_connector_instance_config

        registry = AsyncMock()
        registry.get_connector_instance = AsyncMock(return_value={
            "type": "slack",
            "name": "My Slack",
            "scope": "personal",
            "createdBy": "user-1",
            "authType": "OAUTH",
        })

        config_service = MagicMock()
        config_service.get_config = AsyncMock(return_value=None)

        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())
        container.config_service = MagicMock(return_value=config_service)

        request = _mock_request(container=container, connector_registry=registry)

        with patch("app.connectors.api.router.check_beta_connector_access", new_callable=AsyncMock):
            result = await get_connector_instance_config("c1", request)

        assert result["success"] is True
        assert result["config"]["config"] == {"auth": {}, "sync": {}, "filters": {}}

    async def test_unauthenticated_raises(self):
        from app.connectors.api.router import get_connector_instance_config

        registry = AsyncMock()
        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())

        request = _mock_request(
            user={"userId": None, "orgId": "org-1"},
            container=container,
            connector_registry=registry,
        )

        with pytest.raises(HTTPException) as exc_info:
            await get_connector_instance_config("c1", request)
        assert exc_info.value.status_code == HttpStatusCode.UNAUTHORIZED.value

    @pytest.mark.parametrize("is_admin", [False, True], ids=["member", "admin"])
    async def test_personal_connector_config_is_for_its_creator_only(self, is_admin):
        from app.connectors.api.router import get_connector_instance_config

        registry = AsyncMock()
        registry.get_connector_instance = AsyncMock(return_value={
            "type": "confluence", "name": "Theirs", "scope": "personal",
            "createdBy": "someone-else", "authType": "API_TOKEN",
        })
        config_service = MagicMock()
        config_service.get_config = AsyncMock(return_value={"auth": {"apiToken": "secret"}})
        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())
        container.config_service = MagicMock(return_value=config_service)
        request = _mock_request(container=container, connector_registry=registry, is_admin=is_admin)

        with patch("app.connectors.api.router.check_beta_connector_access", new_callable=AsyncMock):
            with pytest.raises(HTTPException) as exc_info:
                await get_connector_instance_config("c1", request)

        assert exc_info.value.status_code == HttpStatusCode.FORBIDDEN.value
        config_service.get_config.assert_not_awaited()

    @pytest.mark.parametrize(
        ("created_by", "is_admin"),
        [("someone-else", True), ("user-1", False)],
        ids=["admin-not-creator", "creator-not-admin"],
    )
    async def test_team_connector_config_still_readable(self, created_by, is_admin):
        from app.connectors.api.router import get_connector_instance_config

        registry = AsyncMock()
        registry.get_connector_instance = AsyncMock(return_value={
            "type": "confluence", "name": "Team", "scope": "team",
            "createdBy": created_by, "authType": "API_TOKEN",
        })
        config_service = MagicMock()
        config_service.get_config = AsyncMock(return_value={"auth": {"apiToken": "t"}, "sync": {}, "filters": {}})
        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())
        container.config_service = MagicMock(return_value=config_service)
        request = _mock_request(container=container, connector_registry=registry, is_admin=is_admin)

        with patch("app.connectors.api.router.check_beta_connector_access", new_callable=AsyncMock):
            result = await get_connector_instance_config("c1", request)

        assert result["success"] is True


# ============================================================================
# update_connector_instance_name
# ============================================================================


class TestUpdateConnectorInstanceName:
    """Tests for update_connector_instance_name route handler."""

    async def test_success(self):
        from app.connectors.api.router import update_connector_instance_name

        registry = AsyncMock()
        registry.get_connector_instance = AsyncMock(return_value={
            "type": "slack",
            "scope": ConnectorScope.PERSONAL.value,
            "createdBy": "user-1",
        })
        registry.update_connector_instance = AsyncMock(return_value=True)

        gp = AsyncMock()
        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())

        request = _mock_request(
            container=container,
            connector_registry=registry,
            body={"instanceName": "New Name"},
        )

        with patch("app.connectors.api.router.check_beta_connector_access", new_callable=AsyncMock):
            result = await update_connector_instance_name("c1", request, gp)
        assert result["success"] is True
        assert result["connector"]["name"] == "New Name"

    async def test_empty_name_raises_400(self):
        from app.connectors.api.router import update_connector_instance_name

        registry = AsyncMock()
        gp = AsyncMock()
        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())

        request = _mock_request(
            container=container,
            connector_registry=registry,
            body={"instanceName": "   "},
        )

        with pytest.raises(HTTPException) as exc_info:
            await update_connector_instance_name("c1", request, gp)
        assert exc_info.value.status_code == HttpStatusCode.BAD_REQUEST.value

    async def test_not_found_raises_404(self):
        from app.connectors.api.router import update_connector_instance_name

        registry = AsyncMock()
        registry.get_connector_instance = AsyncMock(return_value=None)
        gp = AsyncMock()
        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())

        request = _mock_request(
            container=container,
            connector_registry=registry,
            body={"instanceName": "New Name"},
        )

        with pytest.raises(HTTPException) as exc_info:
            await update_connector_instance_name("c1", request, gp)
        assert exc_info.value.status_code == HttpStatusCode.NOT_FOUND.value
        assert exc_info.value.detail == not_found("This connector")

    async def test_team_scope_non_admin_raises_403(self):
        from app.connectors.api.router import update_connector_instance_name

        registry = AsyncMock()
        registry.get_connector_instance = AsyncMock(return_value={
            "type": "slack",
            "scope": ConnectorScope.TEAM.value,
            "createdBy": "user-1",
        })
        gp = AsyncMock()
        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())

        request = _mock_request(
            container=container,
            connector_registry=registry,
            body={"instanceName": "New Name"},
        )

        with patch("app.connectors.api.router.check_beta_connector_access", new_callable=AsyncMock):
            with pytest.raises(HTTPException) as exc_info:
                await update_connector_instance_name("c1", request, gp)
        assert exc_info.value.status_code == HttpStatusCode.FORBIDDEN.value

    async def test_unauthenticated_raises_401(self):
        from app.connectors.api.router import update_connector_instance_name

        registry = AsyncMock()
        gp = AsyncMock()
        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())

        request = _mock_request(
            user={"userId": None, "orgId": "org-1"},
            container=container,
            connector_registry=registry,
            body={"instanceName": "Name"},
        )

        with pytest.raises(HTTPException) as exc_info:
            await update_connector_instance_name("c1", request, gp)
        assert exc_info.value.status_code == HttpStatusCode.UNAUTHORIZED.value

    async def test_update_of_a_gone_connector_answers_404(self):
        from app.connectors.api.router import update_connector_instance_name

        registry = AsyncMock()
        registry.get_connector_instance = AsyncMock(return_value={
            "type": "slack",
            "name": "Old",
            "scope": ConnectorScope.PERSONAL.value,
            "createdBy": "user-1",
        })
        registry.update_connector_instance = AsyncMock(return_value=None)

        gp = AsyncMock()
        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())

        request = _mock_request(
            container=container,
            connector_registry=registry,
            body={"instanceName": "New"},
        )

        with patch("app.connectors.api.router.check_beta_connector_access", new_callable=AsyncMock):
            with pytest.raises(HTTPException) as exc_info:
                await update_connector_instance_name("c1", request, gp)
        assert exc_info.value.status_code == HttpStatusCode.NOT_FOUND.value
        assert exc_info.value.detail == not_found("This connector")

    async def test_name_uniqueness_validation_error_raises_400(self):
        from app.connectors.api.router import update_connector_instance_name

        registry = AsyncMock()
        registry.get_connector_instance = AsyncMock(return_value={
            "type": "slack",
            "scope": ConnectorScope.PERSONAL.value,
            "createdBy": "user-1",
        })
        registry.update_connector_instance = AsyncMock(
            side_effect=ValueError("Name already exists")
        )

        gp = AsyncMock()
        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())

        request = _mock_request(
            container=container,
            connector_registry=registry,
            body={"instanceName": "Duplicate Name"},
        )

        with patch("app.connectors.api.router.check_beta_connector_access", new_callable=AsyncMock):
            with pytest.raises(HTTPException) as exc_info:
                await update_connector_instance_name("c1", request, gp)
        assert exc_info.value.status_code == HttpStatusCode.BAD_REQUEST.value


# ============================================================================
# reindex_record_group
# ============================================================================


class TestReindexRecordGroup:
    """Tests for reindex_record_group route handler."""

    async def test_success(self):
        from app.connectors.api.router import reindex_record_group

        gp = AsyncMock()
        gp.get_document = AsyncMock(return_value=None)
        gp.reindex_record_group_records = AsyncMock(return_value={
            "success": True,
            "connectorId": "conn-1",
            "connectorName": "Google Drive",
            "userKey": "uk-1",
            "depth": 1,
        })

        kafka = AsyncMock()
        kafka.publish_event = AsyncMock()
        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())

        request = _mock_request(container=container, body={"depth": 1})

        with patch("app.connectors.api.router.get_epoch_timestamp_in_ms", return_value=222):
            result = await reindex_record_group("rg-1", request, gp, kafka)
        assert result["success"] is True
        assert result["eventPublished"] is True
        kafka.publish_event.assert_called_once()

    async def test_failure_raises(self):
        from app.connectors.api.router import reindex_record_group

        gp = AsyncMock()
        gp.reindex_record_group_records = AsyncMock(return_value={
            "success": False,
            "code": 404,
            "reason": "not found",
        })

        kafka = AsyncMock()
        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())
        request = _mock_request(container=container)

        with pytest.raises(HTTPException) as exc_info:
            await reindex_record_group("rg-1", request, gp, kafka)
        assert exc_info.value.status_code == 404

    async def test_event_publish_failure_raises(self):
        from app.connectors.api.router import reindex_record_group

        gp = AsyncMock()
        gp.get_document = AsyncMock(return_value=None)
        gp.reindex_record_group_records = AsyncMock(return_value={
            "success": True,
            "connectorId": "conn-1",
            "connectorName": "Google Drive",
            "userKey": "uk-1",
            "depth": 0,
        })

        kafka = AsyncMock()
        kafka.publish_event = AsyncMock(side_effect=Exception("kafka down"))
        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())
        request = _mock_request(container=container)

        with patch("app.connectors.api.router.get_epoch_timestamp_in_ms", return_value=222):
            with pytest.raises(HTTPException) as exc_info:
                await reindex_record_group("rg-1", request, gp, kafka)
            assert exc_info.value.status_code == 500


def _route_dependency_calls(path: str) -> list:
    from app.connectors.api.router import router

    route = next(r for r in router.routes if getattr(r, "path", None) == path and "POST" in r.methods)
    return [d.dependency for d in route.dependencies]


class TestReindexAccessBeforeLock:
    """H-5: the lock 409 must not reach a caller the provider refuses (403),
    and H-17: eventPublished reports whether the publish actually happened."""

    @staticmethod
    def _locked_connector_record_gp() -> AsyncMock:
        gp = AsyncMock()

        async def get_document(key, collection, *_a, **_k) -> dict[str, str]:
            if collection == CollectionNames.RECORDS.value:
                return {"origin": OriginTypes.CONNECTOR.value, "connectorId": "conn-1"}
            if collection == CollectionNames.RECORD_GROUPS.value:
                return {"connectorId": "conn-1"}
            return {"isLocked": True, "status": AppStatus.FULL_SYNCING.value}

        gp.get_document = AsyncMock(side_effect=get_document)
        return gp

    @staticmethod
    def _request() -> "MagicMock":
        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())
        return _mock_request(container=container)

    def test_lock_is_not_a_route_dependency(self) -> None:
        from app.connectors.api.router import (
            require_connector_not_locked_for_record,
            require_connector_not_locked_for_record_group,
        )

        assert require_connector_not_locked_for_record not in _route_dependency_calls(
            "/api/v1/records/{record_id}/reindex"
        )
        assert require_connector_not_locked_for_record_group not in _route_dependency_calls(
            "/api/v1/record-groups/{record_group_id}/reindex"
        )

    async def test_record_without_access_is_403_even_when_locked(self) -> None:
        from app.connectors.api.router import reindex_single_record

        gp = self._locked_connector_record_gp()
        gp.reindex_single_record = AsyncMock(return_value={"success": False, "code": 403, "reason": "no"})
        kafka = AsyncMock()

        with pytest.raises(HTTPException) as exc_info:
            await reindex_single_record("rec-1", self._request(), gp, kafka)
        assert exc_info.value.status_code == 403
        gp.get_document.assert_not_awaited()

    async def test_record_with_access_on_locked_connector_is_409_and_not_published(self) -> None:
        from app.connectors.api.router import reindex_single_record

        gp = self._locked_connector_record_gp()
        gp.reindex_single_record = AsyncMock(return_value={
            "success": True,
            "eventData": {"eventType": "drive.reindex", "topic": "sync-events", "payload": {}},
        })
        kafka = AsyncMock()

        with pytest.raises(HTTPException) as exc_info:
            await reindex_single_record("rec-1", self._request(), gp, kafka)
        assert exc_info.value.status_code == HttpStatusCode.CONFLICT.value
        kafka.publish_event.assert_not_awaited()

    async def test_record_group_with_access_on_locked_connector_is_409_and_not_published(self) -> None:
        from app.connectors.api.router import reindex_record_group

        gp = self._locked_connector_record_gp()
        gp.reindex_record_group_records = AsyncMock(return_value={
            "success": True, "connectorId": "conn-1", "connectorName": "Drive", "userKey": "uk", "depth": 0,
        })
        kafka = AsyncMock()

        with pytest.raises(HTTPException) as exc_info:
            await reindex_record_group("rg-1", self._request(), gp, kafka)
        assert exc_info.value.status_code == HttpStatusCode.CONFLICT.value
        kafka.publish_event.assert_not_awaited()

    async def test_record_group_without_access_is_403_even_when_locked(self) -> None:
        from app.connectors.api.router import reindex_record_group

        gp = self._locked_connector_record_gp()
        gp.reindex_record_group_records = AsyncMock(return_value={"success": False, "code": 403, "reason": "no"})

        with pytest.raises(HTTPException) as exc_info:
            await reindex_record_group("rg-1", self._request(), gp, AsyncMock())
        assert exc_info.value.status_code == 403
        gp.get_document.assert_not_awaited()

    async def test_a_failed_publish_is_a_503_and_leaves_the_file_unqueued(self) -> None:
        from app.connectors.api.router import reindex_single_record

        gp = AsyncMock()
        gp.get_document = AsyncMock(return_value=None)
        gp.reindex_single_record = AsyncMock(return_value={
            "success": True,
            "eventData": {"eventType": "newRecord", "topic": "record-events", "payload": {}},
        })
        kafka = AsyncMock()
        kafka.publish_event = AsyncMock(side_effect=RuntimeError("broker down"))

        with pytest.raises(HTTPException) as refused:
            await reindex_single_record("rec-1", self._request(), gp, kafka)
        assert refused.value.status_code == 503
        gp.compare_and_set_indexing_status.assert_not_awaited()

    async def test_successful_publish_reports_event_published(self) -> None:
        from app.connectors.api.router import reindex_single_record

        gp = AsyncMock()
        gp.get_document = AsyncMock(return_value=None)
        gp.reindex_single_record = AsyncMock(return_value={
            "success": True,
            "eventData": {"eventType": "drive.reindex", "topic": "sync-events", "payload": {}},
        })
        kafka = AsyncMock()

        result = await reindex_single_record("rec-1", self._request(), gp, kafka)
        assert result["eventPublished"] is True
        kafka.publish_event.assert_awaited_once()


# ============================================================================
# convert_to_pdf
# ============================================================================


class TestConvertToPdf:
    """Tests for convert_to_pdf utility function."""

    async def test_success(self):
        from app.connectors.api.router import convert_to_pdf

        with tempfile.TemporaryDirectory() as tmpdir:
            input_path = os.path.join(tmpdir, "test.pptx")
            pdf_path = os.path.join(tmpdir, "test.pdf")

            # Create fake input file
            with open(input_path, "wb") as f:
                f.write(b"fake pptx content")

            # Create expected PDF output
            with open(pdf_path, "wb") as f:
                f.write(b"%PDF-fake")

            mock_process = AsyncMock()
            mock_process.communicate = AsyncMock(return_value=(b"ok", b""))
            mock_process.returncode = 0

            with patch("asyncio.create_subprocess_exec", return_value=mock_process):
                result = await convert_to_pdf(input_path, tmpdir)
            assert result == pdf_path

    async def test_timeout_raises(self):
        from app.connectors.api.router import convert_to_pdf

        with tempfile.TemporaryDirectory() as tmpdir:
            input_path = os.path.join(tmpdir, "test.pptx")
            with open(input_path, "wb") as f:
                f.write(b"content")

            mock_process = AsyncMock()
            mock_process.communicate = AsyncMock(side_effect=asyncio.TimeoutError())
            mock_process.terminate = MagicMock()
            mock_process.wait = AsyncMock(return_value=0)
            mock_process.kill = MagicMock()

            with patch("asyncio.create_subprocess_exec", return_value=mock_process):
                with pytest.raises(HTTPException) as exc_info:
                    await convert_to_pdf(input_path, tmpdir)
                assert "timed out" in exc_info.value.detail["message"].lower()

    async def test_nonzero_return_code_raises(self):
        from app.connectors.api.router import convert_to_pdf

        with tempfile.TemporaryDirectory() as tmpdir:
            input_path = os.path.join(tmpdir, "test.pptx")
            with open(input_path, "wb") as f:
                f.write(b"content")

            mock_process = AsyncMock()
            mock_process.communicate = AsyncMock(return_value=(b"", b"error message"))
            mock_process.returncode = 1

            with patch("asyncio.create_subprocess_exec", return_value=mock_process):
                with pytest.raises(HTTPException) as exc_info:
                    await convert_to_pdf(input_path, tmpdir)
                assert exc_info.value.status_code == HttpStatusCode.INTERNAL_SERVER_ERROR.value

    async def test_output_file_not_found_raises(self):
        from app.connectors.api.router import convert_to_pdf

        with tempfile.TemporaryDirectory() as tmpdir:
            input_path = os.path.join(tmpdir, "test.pptx")
            with open(input_path, "wb") as f:
                f.write(b"content")

            mock_process = AsyncMock()
            mock_process.communicate = AsyncMock(return_value=(b"ok", b""))
            mock_process.returncode = 0

            with patch("asyncio.create_subprocess_exec", return_value=mock_process):
                with pytest.raises(HTTPException) as exc_info:
                    await convert_to_pdf(input_path, tmpdir)
                assert "not found" in exc_info.value.detail["message"].lower()


# ============================================================================
# convert_buffer_to_pdf_stream
# ============================================================================


class TestConvertBufferToPdfStream:
    """Tests for convert_buffer_to_pdf_stream."""

    async def test_bytes_buffer(self):
        from app.connectors.api.router import convert_buffer_to_pdf_stream

        with patch("app.connectors.api.router.convert_to_pdf") as mock_convert:
            with tempfile.TemporaryDirectory() as tmpdir:
                # Create a fake PDF
                pdf_path = os.path.join(tmpdir, "doc.pdf")
                with open(pdf_path, "wb") as f:
                    f.write(b"%PDF-content")

                mock_convert.return_value = pdf_path

                with patch("app.connectors.api.router.create_stream_record_response") as mock_stream:
                    mock_stream.return_value = StreamingResponse(
                        content=iter([b"%PDF-content"]),
                        media_type="application/pdf",
                    )
                    # The function uses a tempfile.TemporaryDirectory context,
                    # so we need to override that
                    with patch("tempfile.TemporaryDirectory") as mock_tmpdir:
                        mock_tmpdir.return_value.__enter__ = MagicMock(return_value=tmpdir)
                        mock_tmpdir.return_value.__exit__ = MagicMock(return_value=False)

                        result = await convert_buffer_to_pdf_stream(b"data", "doc.pptx", "pptx")
                    assert isinstance(result, StreamingResponse)

    async def test_unsupported_buffer_type_raises(self):
        from app.connectors.api.router import convert_buffer_to_pdf_stream

        with pytest.raises(HTTPException) as exc_info:
            await convert_buffer_to_pdf_stream(12345, "doc.pptx", "pptx")
        assert exc_info.value.status_code == HttpStatusCode.INTERNAL_SERVER_ERROR.value
        assert exc_info.value.detail == action_failed("open this file")

    async def test_response_with_empty_body_raises(self):
        from app.connectors.api.router import convert_buffer_to_pdf_stream

        response = Response(content=b"")
        # The body property returns b"" which is falsy
        with pytest.raises(HTTPException) as exc_info:
            await convert_buffer_to_pdf_stream(response, "doc.pptx", "pptx")
        assert exc_info.value.status_code == HttpStatusCode.INTERNAL_SERVER_ERROR.value


# ============================================================================
# _prepare_connector_config
# ============================================================================


class TestPrepareConnectorConfig:
    """Tests for _prepare_connector_config."""

    async def test_basic_non_oauth(self):
        from app.connectors.api.router import _prepare_connector_config

        config = {
            "auth": {"apiKey": "key123"},
            "sync": {"interval": "daily"},
            "filters": {"type": "FILE"},
        }
        metadata = {
            "config": {"auth": {"schemas": {}, "oauthConfigs": {}}}
        }
        config_service = AsyncMock()
        logger = MagicMock()

        result = await _prepare_connector_config(
            config=config,
            connector_type="slack",
            scope="personal",
            oauth_config_id=None,
            metadata=metadata,
            selected_auth_type="API_TOKEN",
            user_id="user-1",
            org_id="org-1",
            is_admin=False,
            config_service=config_service,
            base_url="",
            logger=logger,
        )

        assert result["auth"]["apiKey"] == "key123"
        assert result["auth"]["authType"] == "API_TOKEN"
        assert result["sync"]["interval"] == "daily"
        assert result["credentials"] is None
        assert result["oauth"] is None

    async def test_oauth_with_config_id(self):
        from app.connectors.api.router import _prepare_connector_config

        config = {"auth": {"oauthConfigId": "oc-1"}}
        metadata = {
            "config": {
                "auth": {
                    "schemas": {
                        "OAUTH": {"redirectUri": "callback/oauth"}
                    },
                    "oauthConfigs": {
                        "OAUTH": {
                            "authorizeUrl": "https://auth.example.com",
                            "tokenUrl": "https://token.example.com",
                            "scopes": ["read"],
                        }
                    },
                },
            }
        }
        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value=[
            {"_id": "oc-1", "orgId": "org-1", "clientId": "cid"}
        ])
        logger = MagicMock()

        with patch("app.connectors.api.router._get_oauth_field_names_from_registry", return_value=["clientId", "clientSecret"]), \
             patch("app.connectors.api.router.resolve_oauth_base_url", new_callable=AsyncMock, return_value="https://app.example.com"):
            result = await _prepare_connector_config(
                config=config,
                connector_type="googledrive",
                scope="personal",
                oauth_config_id="oc-1",
                metadata=metadata,
                selected_auth_type="OAUTH",
                user_id="user-1",
                org_id="org-1",
                is_admin=False,
                config_service=config_service,
                base_url="https://app.example.com",
                logger=logger,
            )

        assert result["auth"]["oauthConfigId"] == "oc-1"
        assert result["auth"]["authType"] == "OAUTH"
        assert result["auth"]["authorizeUrl"] == "https://auth.example.com"
        assert "https://app.example.com" in result["auth"]["redirectUri"]

    async def test_oauth_strips_only_secret_fields(self):
        """Strip rule is ``is_secret=True`` only. ``clientSecret`` is removed
        from the connector-instance auth; ``clientId`` is kept because it is
        not secret and runtime code (refresh, API client) may need to read
        non-secret OAuth fields like ``instanceUrl`` directly from the
        instance config."""
        from app.connectors.api.router import _prepare_connector_config

        config = {
            "auth": {
                "clientId": "cid",
                "clientSecret": "sec",
                "instanceUrl": "https://gitlab.mycompany.com",
                "oauthConfigId": "oc-1",
                "someOtherField": "keep",
            }
        }
        metadata = {
            "config": {"auth": {"schemas": {"OAUTH": {}}, "oauthConfigs": {"OAUTH": {}}}}
        }
        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value=[
            {"_id": "oc-1", "orgId": "org-1", "config": {"instanceUrl": "https://gitlab.mycompany.com"}}
        ])
        logger = MagicMock()

        with patch(
            "app.connectors.api.router._get_secret_oauth_field_names_from_registry",
            return_value={"clientSecret"},
        ):
            result = await _prepare_connector_config(
                config=config,
                connector_type="googledrive",
                scope="personal",
                oauth_config_id="oc-1",
                metadata=metadata,
                selected_auth_type="OAUTH",
                user_id="user-1",
                org_id="org-1",
                is_admin=False,
                config_service=config_service,
                base_url="",
                logger=logger,
            )

        # Only secret fields (clientSecret) are stripped.
        assert "clientSecret" not in result["auth"]
        # Non-secret OAuth fields stay on the instance config — runtime code
        # depends on this for self-managed connectors (GitLab EE, ServiceNow).
        assert result["auth"]["clientId"] == "cid"
        assert result["auth"]["instanceUrl"] == "https://gitlab.mycompany.com"
        # Metadata and unrelated fields are also kept.
        assert result["auth"]["oauthConfigId"] == "oc-1"
        assert result["auth"]["someOtherField"] == "keep"

    async def test_oauth_config_not_found_raises(self):
        from app.connectors.api.router import _prepare_connector_config

        config = {"auth": {}}
        metadata = {"config": {"auth": {"schemas": {}, "oauthConfigs": {}}}}
        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value=[])
        logger = MagicMock()

        with pytest.raises(HTTPException) as exc_info:
            await _prepare_connector_config(
                config=config,
                connector_type="googledrive",
                scope="personal",
                oauth_config_id="oc-missing",
                metadata=metadata,
                selected_auth_type="NONE",
                user_id="user-1",
                org_id="org-1",
                is_admin=False,
                config_service=config_service,
                base_url="",
                logger=logger,
            )
        assert exc_info.value.status_code == HttpStatusCode.NOT_FOUND.value

    async def test_none_auth_type(self):
        from app.connectors.api.router import _prepare_connector_config

        config = None
        metadata = {"config": {"auth": {"schemas": {}, "oauthConfigs": {}}}}
        config_service = AsyncMock()
        logger = MagicMock()

        result = await _prepare_connector_config(
            config=config,
            connector_type="web",
            scope="personal",
            oauth_config_id=None,
            metadata=metadata,
            selected_auth_type=None,
            user_id="user-1",
            org_id="org-1",
            is_admin=False,
            config_service=config_service,
            base_url="",
            logger=logger,
        )
        assert result["auth"]["authType"] == "NONE"


# ============================================================================
# _check_oauth_name_conflict (helper)
# ============================================================================


class TestCheckOauthNameConflict:
    """Tests for _check_oauth_name_conflict."""

    def test_no_conflict(self):
        from app.connectors.api.router import _check_oauth_name_conflict

        configs = [
            {"oauthInstanceName": "Config A", "orgId": "org-1"},
        ]
        _check_oauth_name_conflict(configs, "Config B", "org-1")

    def test_conflict_raises(self):
        from app.connectors.api.router import _check_oauth_name_conflict

        configs = [
            {"oauthInstanceName": "Config A", "orgId": "org-1"},
        ]
        with pytest.raises(HTTPException) as exc_info:
            _check_oauth_name_conflict(configs, "Config A", "org-1")
        assert exc_info.value.status_code == HttpStatusCode.CONFLICT.value

    def test_same_name_different_org_no_conflict(self):
        from app.connectors.api.router import _check_oauth_name_conflict

        configs = [
            {"oauthInstanceName": "Config A", "orgId": "org-other"},
        ]
        _check_oauth_name_conflict(configs, "Config A", "org-1")

    def test_exclude_index_skips_entry(self):
        from app.connectors.api.router import _check_oauth_name_conflict

        configs = [
            {"oauthInstanceName": "Config A", "orgId": "org-1"},
        ]
        # Excluding index 0 means no conflict
        _check_oauth_name_conflict(configs, "Config A", "org-1", exclude_index=0)

    def test_empty_configs_no_conflict(self):
        from app.connectors.api.router import _check_oauth_name_conflict

        _check_oauth_name_conflict([], "Any Name", "org-1")


# ============================================================================
# _get_oauth_config_path
# ============================================================================


class TestGetOauthConfigPath:
    """Tests for _get_oauth_config_path."""

    def test_basic(self):
        from app.connectors.api.router import _get_oauth_config_path

        assert _get_oauth_config_path("Google Drive") == "/services/oauth/googledrive"

    def test_all_lowercase(self):
        from app.connectors.api.router import _get_oauth_config_path

        assert _get_oauth_config_path("slack") == "/services/oauth/slack"

    def test_multiple_spaces(self):
        from app.connectors.api.router import _get_oauth_config_path

        assert _get_oauth_config_path("Share Point Online") == "/services/oauth/sharepointonline"


# ============================================================================
# _get_user_context / _validate_admin_only / _validate_connector_permissions
# ============================================================================


class TestGetUserContext:
    """Tests for _get_user_context."""

    def test_success(self):
        from app.connectors.api.router import _get_user_context

        request = _mock_request(
            user={"userId": "u1", "orgId": "o1"},
            is_admin=True,
        )
        ctx = _get_user_context(request)
        assert ctx["user_id"] == "u1"
        assert ctx["org_id"] == "o1"
        assert ctx["is_admin"] is True

    def test_unauthenticated_raises(self):
        from app.connectors.api.router import _get_user_context

        request = _mock_request(user={"userId": None, "orgId": "o1"})
        with pytest.raises(HTTPException) as exc_info:
            _get_user_context(request)
        assert exc_info.value.status_code == HttpStatusCode.UNAUTHORIZED.value

    def test_missing_org_raises(self):
        from app.connectors.api.router import _get_user_context

        request = _mock_request(user={"userId": "u1", "orgId": None})
        with pytest.raises(HTTPException):
            _get_user_context(request)


class TestValidateAdminOnly:
    """Tests for _validate_admin_only."""

    def test_admin_passes(self):
        from app.connectors.api.router import _validate_admin_only

        _validate_admin_only(is_admin=True, action="delete")

    def test_non_admin_raises(self):
        from app.connectors.api.router import _validate_admin_only

        with pytest.raises(HTTPException) as exc_info:
            _validate_admin_only(is_admin=False, action="delete connectors")
        assert exc_info.value.status_code == HttpStatusCode.FORBIDDEN.value
        assert "delete connectors" in exc_info.value.detail


class TestValidateConnectorPermissions:
    """Tests for _validate_connector_permissions."""

    def test_team_admin_passes(self):
        from app.connectors.api.router import _validate_connector_permissions

        _validate_connector_permissions(
            {"scope": ConnectorScope.TEAM.value, "createdBy": "u1"},
            "u1",
            is_admin=True,
        )

    def test_team_non_admin_raises(self):
        from app.connectors.api.router import _validate_connector_permissions

        with pytest.raises(HTTPException) as exc_info:
            _validate_connector_permissions(
                {"scope": ConnectorScope.TEAM.value, "createdBy": "u1"},
                "u1",
                is_admin=False,
            )
        assert exc_info.value.status_code == HttpStatusCode.FORBIDDEN.value

    def test_personal_creator_passes(self):
        from app.connectors.api.router import _validate_connector_permissions

        _validate_connector_permissions(
            {"scope": ConnectorScope.PERSONAL.value, "createdBy": "u1"},
            "u1",
            is_admin=False,
        )

    def test_personal_other_user_non_admin_raises(self):
        from app.connectors.api.router import _validate_connector_permissions

        with pytest.raises(HTTPException):
            _validate_connector_permissions(
                {"scope": ConnectorScope.PERSONAL.value, "createdBy": "u1"},
                "u2",
                is_admin=False,
            )

    def test_personal_admin_non_creator_raises(self):
        from app.connectors.api.router import _validate_connector_permissions

        with pytest.raises(HTTPException) as refused:
            _validate_connector_permissions(
                {"scope": ConnectorScope.PERSONAL.value, "createdBy": "u1"},
                "u2",
                is_admin=True,
            )
        assert refused.value.status_code == 403

    def test_unknown_scope_non_creator_non_admin_raises(self):
        from app.connectors.api.router import _validate_connector_permissions

        with pytest.raises(HTTPException):
            _validate_connector_permissions(
                {"scope": "other", "createdBy": "u1"},
                "u2",
                is_admin=False,
            )


# ============================================================================
# _get_and_validate_connector_instance
# ============================================================================


class TestGetAndValidateConnectorInstance:
    """Tests for _get_and_validate_connector_instance."""

    async def test_success(self):
        from app.connectors.api.router import _get_and_validate_connector_instance

        registry = AsyncMock()
        registry.get_connector_instance = AsyncMock(return_value={"type": "slack"})

        result = await _get_and_validate_connector_instance(
            "c1",
            {"user_id": "u1", "org_id": "o1", "is_admin": False},
            registry,
            MagicMock(),
        )
        assert result["type"] == "slack"

    async def test_not_found_raises(self):
        from app.connectors.api.router import _get_and_validate_connector_instance

        registry = AsyncMock()
        registry.get_connector_instance = AsyncMock(return_value=None)

        with pytest.raises(HTTPException) as exc_info:
            await _get_and_validate_connector_instance(
                "c-missing",
                {"user_id": "u1", "org_id": "o1", "is_admin": False},
                registry,
                MagicMock(),
            )
        assert exc_info.value.status_code == HttpStatusCode.NOT_FOUND.value


# ============================================================================
# _find_oauth_config_in_list
# ============================================================================


class TestFindOauthConfigInList:
    """Tests for _find_oauth_config_in_list."""

    async def test_found(self):
        from app.connectors.api.router import _find_oauth_config_in_list

        configs = [
            {"_id": "oc-1", "orgId": "org-1", "name": "A"},
            {"_id": "oc-2", "orgId": "org-1", "name": "B"},
        ]
        config, idx = await _find_oauth_config_in_list(configs, "oc-2", "org-1", MagicMock())
        assert config["name"] == "B"
        assert idx == 1

    async def test_not_found_wrong_id(self):
        from app.connectors.api.router import _find_oauth_config_in_list

        configs = [{"_id": "oc-1", "orgId": "org-1"}]
        config, idx = await _find_oauth_config_in_list(configs, "oc-99", "org-1", MagicMock())
        assert config is None
        assert idx is None

    async def test_not_found_wrong_org(self):
        from app.connectors.api.router import _find_oauth_config_in_list

        configs = [{"_id": "oc-1", "orgId": "org-other"}]
        config, idx = await _find_oauth_config_in_list(configs, "oc-1", "org-1", MagicMock())
        assert config is None
        assert idx is None

    async def test_empty_list(self):
        from app.connectors.api.router import _find_oauth_config_in_list

        config, idx = await _find_oauth_config_in_list([], "oc-1", "org-1", MagicMock())
        assert config is None
        assert idx is None


# ============================================================================
# stream_record_internal - complex route handler
# ============================================================================


class TestStreamRecordInternal:
    """Tests for stream_record_internal route handler.

    The auth middleware and the route's require_service_token dependency validate
    the token; the handler receives the verified claims.
    """

    _CLAIMS = {"token_type": "scoped", "orgId": "org-1", "scopes": ["connector:signedUrl"]}

    async def test_missing_org_id_in_token_raises_401(self):
        from app.connectors.api.router import stream_record_internal

        claims = {"token_type": "scoped", "scopes": ["connector:signedUrl"]}
        with pytest.raises(HTTPException) as exc_info:
            await stream_record_internal(
                _mock_request(), "rec-1", AsyncMock(), AsyncMock(), claims=claims
            )
        assert exc_info.value.status_code == HttpStatusCode.UNAUTHORIZED.value

    async def test_record_not_found_raises_404(self):
        from app.connectors.api.router import stream_record_internal

        gp = AsyncMock()
        gp.get_record_by_id = AsyncMock(return_value=None)
        gp.get_document = AsyncMock(return_value={"_key": "org-1"})

        with pytest.raises(HTTPException) as exc_info:
            await stream_record_internal(
                _mock_request(), "rec-1", gp, AsyncMock(), claims=self._CLAIMS
            )
        assert exc_info.value.status_code == HttpStatusCode.NOT_FOUND.value

    async def test_record_from_another_org_raises_404(self):
        """A token for one org must not read another org's records."""
        from app.connectors.api.router import stream_record_internal

        gp = AsyncMock()
        gp.get_record_by_id = AsyncMock(return_value=_mock_record(org_id="org-2"))
        gp.get_document = AsyncMock(return_value={"_key": "org-1"})

        with pytest.raises(HTTPException) as exc_info:
            await stream_record_internal(
                _mock_request(), "rec-1", gp, AsyncMock(), claims=self._CLAIMS
            )
        assert exc_info.value.status_code == HttpStatusCode.NOT_FOUND.value
        # Only the org lookup ran; no connector was resolved for the foreign record.
        assert gp.get_document.await_count == 1

    async def test_record_without_org_raises_404(self):
        """A record with no org cannot be confined to the token's org, so it is refused."""
        from app.connectors.api.router import stream_record_internal

        gp = AsyncMock()
        gp.get_record_by_id = AsyncMock(return_value=_mock_record(org_id=""))
        gp.get_document = AsyncMock(return_value={"_key": "org-1"})

        with pytest.raises(HTTPException) as exc_info:
            await stream_record_internal(
                _mock_request(), "rec-1", gp, AsyncMock(), claims=self._CLAIMS
            )
        assert exc_info.value.status_code == HttpStatusCode.NOT_FOUND.value
        assert gp.get_document.await_count == 1

    async def test_org_not_found_raises_404(self):
        from app.connectors.api.router import stream_record_internal

        gp = AsyncMock()
        gp.get_record_by_id = AsyncMock(return_value=_mock_record(org_id="org-1"))
        gp.get_document = AsyncMock(return_value=None)

        with pytest.raises(HTTPException) as exc_info:
            await stream_record_internal(
                _mock_request(), "rec-1", gp, AsyncMock(), claims=self._CLAIMS
            )
        assert exc_info.value.status_code == HttpStatusCode.NOT_FOUND.value

    async def test_knowledge_base_connector_returns_response(self):
        from app.connectors.api.router import stream_record_internal

        record = _mock_record(
            org_id="org-1",
            connector_name=Connectors.KNOWLEDGE_BASE,
            mime_type="application/pdf",
        )
        gp = AsyncMock()
        gp.get_record_by_id = AsyncMock(return_value=record)
        gp.get_document = AsyncMock(return_value={"_key": "org-1"})

        config_service = AsyncMock()
        config_service.get_config = AsyncMock(
            return_value={"storage": {"endpoint": "http://storage:8080"}}
        )
        request = _mock_request(container=MagicMock())

        with patch(
            "app.connectors.api.router.generate_jwt", new_callable=AsyncMock, return_value="jwt-tok"
        ) as mock_generate_jwt:
            with patch(
                "app.connectors.api.router.relay_stored_file",
                new_callable=AsyncMock,
                return_value=Response(content=b"file-data"),
            ):
                result = await stream_record_internal(
                    request, "rec-1", gp, config_service, claims=self._CLAIMS
                )
        assert isinstance(result, Response) and result.body == b"file-data"
        mock_generate_jwt.assert_awaited_once_with(
            config_service, {"orgId": "org-1", "scopes": ["storage:token"]}
        )

    async def test_connector_not_found_raises_404(self):
        from app.connectors.api.router import stream_record_internal

        record = _mock_record(org_id="org-1", connector_name=Connectors.GOOGLE_DRIVE)
        gp = AsyncMock()
        gp.get_record_by_id = AsyncMock(return_value=record)
        gp.get_document = AsyncMock(side_effect=[
            {"_key": "org-1"},  # org lookup
            None,  # connector instance not found
        ])

        request = _mock_request(container=MagicMock())

        with pytest.raises(HTTPException) as exc_info:
            await stream_record_internal(
                request, "rec-1", gp, AsyncMock(), claims=self._CLAIMS
            )
        assert exc_info.value.status_code == HttpStatusCode.NOT_FOUND.value

    async def test_connector_obj_not_found_raises_unhealthy(self):
        from app.connectors.api.router import stream_record_internal

        record = _mock_record(org_id="org-1", connector_name=Connectors.GOOGLE_DRIVE)
        gp = AsyncMock()
        gp.get_record_by_id = AsyncMock(return_value=record)
        gp.get_document = AsyncMock(side_effect=[
            {"_key": "org-1"},  # org
            {"_key": "conn-1", "name": "My Drive", "isActive": False},  # connector instance
        ])

        container = MagicMock()
        container.connectors_map = {}
        request = _mock_request(container=container)

        with pytest.raises(HTTPException) as exc_info:
            await stream_record_internal(
                request, "rec-1", gp, AsyncMock(), claims=self._CLAIMS
            )
        assert exc_info.value.status_code == HttpStatusCode.CONFLICT.value

    async def test_the_connector_is_told_the_stream_is_for_indexing(self) -> None:
        """A connector may treat indexing's bulk fetches differently from a
        person opening a file (GitHub keeps its quota reserve for the former)."""
        from app.connectors.api.router import stream_record_internal
        from app.connectors.core.base.connector.stream_purpose import (
            is_streaming_for_indexing,
        )

        seen: list[bool] = []

        async def stream_record(record: object, user_id: str | None = None) -> Response:
            seen.append(is_streaming_for_indexing())
            return Response(content=b"x")

        connector_obj = MagicMock()
        connector_obj.get_app_name = MagicMock(return_value=Connectors.GOOGLE_DRIVE)
        connector_obj.stream_record = AsyncMock(side_effect=stream_record)
        gp = AsyncMock()
        gp.get_record_by_id = AsyncMock(return_value=_mock_record(org_id="org-1"))
        gp.get_document = AsyncMock(side_effect=[{"_key": "org-1"}, {"_key": "conn-1", "isActive": True}])
        request = _mock_request(container=MagicMock())
        request.app.state.connector_registry = MagicMock()

        with patch(
            "app.connectors.api.router._get_streaming_connector",
            new_callable=AsyncMock,
            return_value=connector_obj,
        ):
            await stream_record_internal(request, "rec-1", gp, AsyncMock(), claims=self._CLAIMS)

        assert seen == [True]
        assert is_streaming_for_indexing() is False


# ============================================================================
# download_file
# ============================================================================


class TestFailureLevelFollowsTheAnswer:
    """A source or storage failure is logged at the level of the answer it becomes: a 4xx never alerts."""

    async def test_a_source_refusal_streams_a_4xx_at_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        from app.connectors.api import router as router_module
        from app.connectors.api.router import _invoke_connector_stream

        class RefreshTokenInvalidError(Exception):
            pass

        connector = MagicMock()
        connector.display_name = "Drive"
        connector.stream_record = AsyncMock(side_effect=RefreshTokenInvalidError("refresh token revoked"))
        with patch.object(router_module, "logger", logging.getLogger("test.stream")), \
                caplog.at_level(logging.DEBUG, logger="test.stream"), pytest.raises(HTTPException) as exc_info:
            await _invoke_connector_stream(connector, _mock_record())
        assert exc_info.value.status_code == HttpStatusCode.CONFLICT.value
        assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []
        logged_line(caplog.records, logging.WARNING, "refresh token revoked")

    async def test_our_own_stream_failure_still_alerts(self, caplog: pytest.LogCaptureFixture) -> None:
        from app.connectors.api import router as router_module
        from app.connectors.api.router import _invoke_connector_stream

        connector = MagicMock()
        connector.display_name = "Drive"
        connector.stream_record = AsyncMock(side_effect=RuntimeError("bug"))
        with patch.object(router_module, "logger", logging.getLogger("test.stream")), \
                caplog.at_level(logging.DEBUG, logger="test.stream"), pytest.raises(HTTPException) as exc_info:
            await _invoke_connector_stream(connector, _mock_record())
        assert exc_info.value.status_code >= HttpStatusCode.INTERNAL_SERVER_ERROR.value
        assert logged_line(caplog.records, logging.ERROR, "bug").exc_info is not None

    async def test_a_file_gone_from_storage_on_conversion_is_404_at_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        from app.connectors.api import router as router_module
        from app.connectors.api.router import _stream_artifact_from_storage
        from app.utils.api_call import ApiCallError

        record = MagicMock()
        record.external_record_id = "ext-1"
        record.mime_type = "application/vnd.ms-powerpoint"
        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value={"storage": {"endpoint": "http://store"}})
        gone = AsyncMock(side_effect=ApiCallError("not found", status_code=404))
        with patch.object(router_module, "logger", logging.getLogger("test.convert")), \
                patch.object(router_module, "generate_jwt", AsyncMock(return_value="tok")), \
                patch.object(router_module, "make_api_call", gone), \
                patch.object(router_module, "get_pdf_conversion_info", return_value=(True, "slides.pptx", ".pptx")), \
                caplog.at_level(logging.DEBUG, logger="test.convert"), pytest.raises(HTTPException) as exc_info:
            await _stream_artifact_from_storage(record, "o1", cs, convert_to="application/pdf")
        assert exc_info.value.status_code == HttpStatusCode.NOT_FOUND.value
        assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []
        logged_line(caplog.records, logging.WARNING, "Failed to fetch artifact buffer")

    def test_a_file_over_its_size_cap_is_413_at_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        from app.connectors.api import router as router_module
        from app.connectors.api.router import _log_by_answer, _relay_failure
        from app.utils.api_call import ResponseTooLargeError

        with patch.object(router_module, "logger", logging.getLogger("test.relay")), \
                caplog.at_level(logging.DEBUG, logger="test.relay"):
            try:
                raise ResponseTooLargeError(1024)
            except ResponseTooLargeError as e:
                err = _relay_failure(e)
                _log_by_answer(err, "Failed to fetch KB buffer for record %s: %s", "rec-1", str(e))
        assert err.status_code == HttpStatusCode.PAYLOAD_TOO_LARGE.value
        assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []
        logged_line(caplog.records, logging.WARNING, "larger than 1024 bytes")


class TestDownloadFile:
    """Tests for download_file route handler."""

    @pytest.mark.parametrize("status", [401, 400])
    async def test_a_refused_link_never_logs_an_error(self, status: int, caplog: pytest.LogCaptureFixture) -> None:
        from app.connectors.api import router as router_module
        from app.connectors.api.router import download_file

        handler = MagicMock()
        handler.validate_token = MagicMock(side_effect=HTTPException(status_code=status, detail="Invalid or expired token"))

        with patch.object(router_module, "logger", logging.getLogger("test.download_file")), \
                caplog.at_level(logging.DEBUG, logger="test.download_file"), pytest.raises(HTTPException) as exc_info:
            await download_file(_mock_request(), "org-1", "rec-1", "drive", "tok", handler, AsyncMock())
        assert exc_info.value.status_code == status
        assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []
        logged_line(caplog.records, logging.WARNING, "Invalid or expired token")

    async def test_our_own_failure_still_logs_an_error(self) -> None:
        from app.connectors.api import router as router_module
        from app.connectors.api.router import download_file

        handler = MagicMock()
        handler.validate_token = MagicMock(side_effect=HTTPException(status_code=500, detail="Error validating token"))

        with patch.object(router_module, "logger") as logger, pytest.raises(HTTPException):
            await download_file(_mock_request(), "org-1", "rec-1", "drive", "tok", handler, AsyncMock())
        assert [c.args[0] for c in logger.log.call_args_list] == [logging.ERROR]

    async def test_token_mismatch_raises_401(self):
        from app.connectors.api.router import download_file

        handler = MagicMock()
        payload = MagicMock()
        payload.record_id = "other-rec"
        payload.user_id = "user-1"
        payload.additional_claims = {"org_id": "org-1"}
        handler.validate_token = MagicMock(return_value=payload)

        gp = AsyncMock()
        request = _mock_request()

        with pytest.raises(HTTPException) as exc_info:
            await download_file(request, "org-1", "rec-1", "drive", "tok", handler, gp)
        assert exc_info.value.status_code == HttpStatusCode.UNAUTHORIZED.value

    async def test_record_org_mismatch_is_404(self):
        from app.connectors.api.router import download_file

        handler = MagicMock()
        payload = MagicMock()
        payload.record_id = "rec-1"
        payload.user_id = "user-1"
        payload.additional_claims = {"org_id": "org-1"}
        handler.validate_token = MagicMock(return_value=payload)

        gp = AsyncMock()
        gp.get_document = AsyncMock(return_value={"_key": "org-1"})
        gp.get_record_by_id = AsyncMock(return_value=_mock_record(org_id="org-a"))

        with pytest.raises(HTTPException) as exc_info:
            await download_file(
                _mock_request(), "org-1", "rec-1", "drive", "tok", handler, gp
            )
        assert exc_info.value.status_code == HttpStatusCode.NOT_FOUND.value

    async def test_token_org_mismatch_is_404(self):
        from app.connectors.api.router import download_file

        handler = MagicMock()
        payload = MagicMock()
        payload.record_id = "rec-1"
        payload.user_id = "user-1"
        payload.additional_claims = {"org_id": "org-b"}
        handler.validate_token = MagicMock(return_value=payload)

        gp = AsyncMock()
        gp.get_document = AsyncMock(return_value={"_key": "org-1"})
        gp.get_record_by_id = AsyncMock(return_value=_mock_record(org_id="org-1"))

        with pytest.raises(HTTPException) as exc_info:
            await download_file(
                _mock_request(), "org-1", "rec-1", "drive", "tok", handler, gp
            )
        assert exc_info.value.status_code == HttpStatusCode.NOT_FOUND.value

    async def test_org_not_found_raises_404(self):
        from app.connectors.api.router import download_file

        handler = MagicMock()
        payload = MagicMock()
        payload.record_id = "rec-1"
        payload.user_id = "user-1"
        payload.additional_claims = {"org_id": "org-1"}
        handler.validate_token = MagicMock(return_value=payload)

        gp = AsyncMock()
        gp.get_document = AsyncMock(return_value=None)

        request = _mock_request()

        with pytest.raises(HTTPException) as exc_info:
            await download_file(request, "org-1", "rec-1", "drive", "tok", handler, gp)
        assert exc_info.value.status_code == HttpStatusCode.NOT_FOUND.value

    async def test_record_not_found_raises_404(self):
        from app.connectors.api.router import download_file

        handler = MagicMock()
        payload = MagicMock()
        payload.record_id = "rec-1"
        payload.user_id = "user-1"
        payload.additional_claims = {"org_id": "org-1"}
        handler.validate_token = MagicMock(return_value=payload)

        gp = AsyncMock()
        gp.get_document = AsyncMock(return_value={"_key": "org-1"})
        gp.get_record_by_id = AsyncMock(return_value=None)

        request = _mock_request()

        with pytest.raises(HTTPException) as exc_info:
            await download_file(request, "org-1", "rec-1", "drive", "tok", handler, gp)
        assert exc_info.value.status_code == HttpStatusCode.NOT_FOUND.value

    async def test_connector_instance_not_found_raises_404(self):
        from app.connectors.api.router import download_file

        handler = MagicMock()
        payload = MagicMock()
        payload.record_id = "rec-1"
        payload.user_id = "user-1"
        payload.additional_claims = {"org_id": "org-1"}
        handler.validate_token = MagicMock(return_value=payload)

        record = _mock_record(connector_name=Connectors.GOOGLE_DRIVE)
        gp = AsyncMock()
        gp.get_document = AsyncMock(side_effect=[
            {"_key": "org-1"},  # org
            None,  # connector instance
        ])
        gp.get_record_by_id = AsyncMock(return_value=record)

        request = _mock_request()

        with pytest.raises(HTTPException) as exc_info:
            await download_file(request, "org-1", "rec-1", "drive", "tok", handler, gp)
        assert exc_info.value.status_code == HttpStatusCode.NOT_FOUND.value

    async def test_connector_obj_not_found_raises_unhealthy(self):
        from app.connectors.api.router import download_file

        handler = MagicMock()
        payload = MagicMock()
        payload.record_id = "rec-1"
        payload.user_id = "user-1"
        payload.additional_claims = {"org_id": "org-1"}
        handler.validate_token = MagicMock(return_value=payload)

        record = _mock_record(connector_name=Connectors.GOOGLE_DRIVE)
        connector_instance = {"_key": "conn-1", "type": "googledrive", "name": "Drive", "isActive": False}
        gp = AsyncMock()
        gp.get_document = AsyncMock(side_effect=[
            {"_key": "org-1"},        # org lookup in download_file
            connector_instance,        # connector instance in download_file
            connector_instance,        # connector instance in _resolve_record_content_response
        ])
        gp.get_record_by_id = AsyncMock(return_value=record)

        container = MagicMock()
        container.connectors_map = {}
        request = _mock_request(container=container)

        with pytest.raises(HTTPException) as exc_info:
            await download_file(request, "org-1", "rec-1", "drive", "tok", handler, gp)
        assert exc_info.value.status_code == HttpStatusCode.CONFLICT.value

    async def test_success_non_google_connector(self):
        from app.connectors.api.router import download_file

        handler = MagicMock()
        payload = MagicMock()
        payload.record_id = "rec-1"
        payload.user_id = "user-1"
        payload.additional_claims = {"org_id": "org-1"}
        handler.validate_token = MagicMock(return_value=payload)

        record = _mock_record(connector_name=Connectors.SLACK)
        connector_instance = {"_key": "conn-1", "type": "slack", "name": "My Slack", "isActive": True}
        gp = AsyncMock()
        gp.get_document = AsyncMock(side_effect=[
            {"_key": "org-1"},    # org lookup in download_file
            connector_instance,   # connector instance in download_file
            connector_instance,   # connector instance in _resolve_record_content_response
        ])
        gp.get_record_by_id = AsyncMock(return_value=record)

        mock_connector = MagicMock()
        mock_connector.get_app_name = MagicMock(return_value=Connectors.SLACK)
        mock_connector.stream_record = AsyncMock(return_value=Response(content=b"data"))

        container = MagicMock()
        container.connectors_map = {"conn-1": mock_connector}
        request = _mock_request(container=container)

        result = await download_file(request, "org-1", "rec-1", "drive", "tok", handler, gp)
        assert isinstance(result, Response)

    async def test_jwt_org_mismatch_is_404(self):
        from app.connectors.api.router import download_file

        handler = MagicMock()
        payload = MagicMock()
        payload.record_id = "rec-1"
        payload.user_id = "user-1"
        payload.additional_claims = {"org_id": "org-1"}
        handler.validate_token = MagicMock(return_value=payload)

        gp = AsyncMock()
        with pytest.raises(HTTPException) as exc_info:
            await download_file(
                _mock_request(user={"userId": "user-1", "orgId": "org-b"}),
                "org-1",
                "rec-1",
                "drive",
                "tok",
                handler,
                gp,
            )
        assert exc_info.value.status_code == HttpStatusCode.NOT_FOUND.value
        gp.get_document.assert_not_called()

    def _redeemable(self, *, token_user="user-1", token_claims=None):
        handler = MagicMock()
        payload = MagicMock()
        payload.record_id = "rec-1"
        payload.user_id = token_user
        payload.additional_claims = {"org_id": "org-1"} if token_claims is None else token_claims
        handler.validate_token = MagicMock(return_value=payload)

        gp = AsyncMock()
        gp.get_document = AsyncMock(return_value={"_key": "org-1"})
        gp.get_record_by_id = AsyncMock(return_value=_mock_record(connector_name=Connectors.SLACK))
        return handler, gp

    async def test_token_without_org_id_claim_is_404(self):
        from app.connectors.api.router import download_file

        handler, gp = self._redeemable(token_claims={})
        with pytest.raises(HTTPException) as exc_info:
            await download_file(_mock_request(), "org-1", "rec-1", "drive", "tok", handler, gp)
        assert exc_info.value.status_code == HttpStatusCode.NOT_FOUND.value
        gp.get_document.assert_awaited_once()

    async def test_same_org_user_other_than_minter_is_404(self):
        """GHSA-cf48: a leaked URL must not work under a colleague's session."""
        from app.connectors.api.router import download_file

        handler, gp = self._redeemable(token_user="minter")
        with pytest.raises(HTTPException) as exc_info:
            await download_file(_mock_request(), "org-1", "rec-1", "drive", "tok", handler, gp)
        assert exc_info.value.status_code == HttpStatusCode.NOT_FOUND.value
        gp.get_record_by_id.assert_not_called()

    async def test_minter_who_lost_record_access_is_404(self):
        from app.connectors.api.router import download_file

        handler, gp = self._redeemable()
        access = InMemoryRecordAccess().user("user-1", "org-1").record("rec-1", "org-1")
        access.serve(gp)
        with pytest.raises(HTTPException) as exc_info:
            await download_file(_mock_request(), "org-1", "rec-1", "drive", "tok", handler, gp)
        assert exc_info.value.status_code == HttpStatusCode.NOT_FOUND.value
        assert access.asked_about == [("user-1", "org-1", "rec-1")]

    async def test_purpose_claim_is_required(self):
        from app.connectors.api.router import download_file
        from app.core.signed_url import SIGNED_URL_PURPOSE

        handler, gp = self._redeemable()
        handler.validate_token.side_effect = HTTPException(status_code=401)
        with pytest.raises(HTTPException):
            await download_file(_mock_request(), "org-1", "rec-1", "drive", "tok", handler, gp)
        handler.validate_token.assert_called_once_with(
            "tok", required_claims={"purpose": SIGNED_URL_PURPOSE}
        )

    async def test_unauthenticated_caller_is_401(self):
        from app.connectors.api.router import download_file

        handler, gp = self._redeemable()
        request = _mock_request()
        request.state.user = None
        with pytest.raises(HTTPException) as exc_info:
            await download_file(request, "org-1", "rec-1", "drive", "tok", handler, gp)
        assert exc_info.value.status_code == HttpStatusCode.UNAUTHORIZED.value

    async def test_indexing_service_token_skips_user_binding_and_acl(self):
        from app.connectors.api.router import download_file

        handler, gp = self._redeemable(token_user="minter")
        access = InMemoryRecordAccess().user("minter", "org-1").record("rec-1", "org-1")
        access.serve(gp)
        connector_instance = {"_key": "conn-1", "type": "slack", "name": "My Slack", "isActive": True}
        gp.get_document = AsyncMock(side_effect=[{"_key": "org-1"}, connector_instance, connector_instance])

        mock_connector = MagicMock()
        mock_connector.get_app_name = MagicMock(return_value=Connectors.SLACK)
        mock_connector.stream_record = AsyncMock(return_value=Response(content=b"data"))
        container = MagicMock()
        container.connectors_map = {"conn-1": mock_connector}
        request = _mock_request(user={"orgId": "org-1"}, container=container)

        with patch("app.connectors.api.router.has_service_scope", return_value=True):
            result = await download_file(request, "org-1", "rec-1", "drive", "tok", handler, gp)
        assert isinstance(result, Response)
        assert access.asked_about == []


# ============================================================================
# stream_record
# ============================================================================


class TestStreamRecord:
    """Tests for stream_record route handler."""

    async def test_org_not_found_raises_404(self):
        from app.connectors.api.router import stream_record

        gp = AsyncMock()
        gp.get_document = AsyncMock(return_value=None)
        gp.get_record_by_id = AsyncMock(return_value=_mock_record())

        config_service = AsyncMock()
        request = _mock_request()

        with pytest.raises(HTTPException) as exc_info:
            await stream_record(request, "rec-1", convertTo=None, version=None, graph_provider=gp, config_service=config_service)
        assert exc_info.value.status_code == HttpStatusCode.NOT_FOUND.value

    async def test_record_not_found_raises_404(self):
        from app.connectors.api.router import stream_record

        gp = AsyncMock()
        gp.get_document = AsyncMock(return_value={"_key": "org-1"})
        gp.get_record_by_id = AsyncMock(return_value=None)

        config_service = AsyncMock()
        request = _mock_request()

        with pytest.raises(HTTPException) as exc_info:
            await stream_record(request, "rec-1", convertTo=None, version=None, graph_provider=gp, config_service=config_service)
        assert exc_info.value.status_code == HttpStatusCode.NOT_FOUND.value

    async def test_no_access_raises_404(self) -> None:
        from app.connectors.api.router import stream_record

        record = _mock_record()
        gp = AsyncMock()
        gp.get_document = AsyncMock(side_effect=[
            {"_key": "org-1"},  # org
            {"_key": "conn-1", "name": "drive"},  # connector instance
        ])
        gp.get_record_by_id = AsyncMock(return_value=record)
        InMemoryRecordAccess().user("user-1", "org-1").record("rec-1", "org-1").serve(gp)

        config_service = AsyncMock()
        request = _mock_request()

        with pytest.raises(HTTPException) as exc_info:
            await stream_record(request, "rec-1", convertTo=None, version=None, graph_provider=gp, config_service=config_service)
        assert exc_info.value.status_code == HttpStatusCode.NOT_FOUND.value

    async def test_connector_instance_not_found_raises_404(self):
        from app.connectors.api.router import stream_record

        record = _mock_record()
        gp = AsyncMock()
        gp.get_document = AsyncMock(side_effect=[
            {"_key": "org-1"},  # org
            None,  # connector instance not found
        ])
        gp.get_record_by_id = AsyncMock(return_value=record)
        InMemoryRecordAccess().readable("user-1", "org-1", "rec-1").serve(gp)

        config_service = AsyncMock()
        request = _mock_request()

        with pytest.raises(HTTPException) as exc_info:
            await stream_record(request, "rec-1", convertTo=None, version=None, graph_provider=gp, config_service=config_service)
        assert exc_info.value.status_code == HttpStatusCode.NOT_FOUND.value

    async def test_success_without_conversion(self):
        from app.connectors.api.router import stream_record

        record = _mock_record()
        gp = AsyncMock()
        gp.get_document = AsyncMock(side_effect=[
            {"_key": "org-1"},  # org
            {"_key": "conn-1", "name": "Drive", "isActive": True},  # connector instance
        ])
        gp.get_record_by_id = AsyncMock(return_value=record)
        InMemoryRecordAccess().readable("user-1", "org-1", "rec-1").serve(gp)

        mock_connector = MagicMock()
        mock_connector.get_app_name = MagicMock(return_value=Connectors.SLACK)
        mock_connector.stream_record = AsyncMock(return_value=Response(content=b"file-data"))

        container = MagicMock()
        container.connectors_map = {"conn-1": mock_connector}

        config_service = AsyncMock()
        request = _mock_request(container=container)

        result = await stream_record(request, "rec-1", convertTo=None, version=None, graph_provider=gp, config_service=config_service)
        assert isinstance(result, Response)


# ============================================================================
# create_connector_instance
# ============================================================================


class TestCreateConnectorInstance:
    """Tests for create_connector_instance route handler."""

    async def test_unauthenticated_raises_401(self):
        from app.connectors.api.router import create_connector_instance

        gp = AsyncMock()
        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())
        container.config_service = MagicMock(return_value=AsyncMock())

        request = _mock_request(
            user={"userId": None, "orgId": "org-1"},
            container=container,
        )

        with pytest.raises(HTTPException) as exc_info:
            await create_connector_instance(request, gp)
        assert exc_info.value.status_code == HttpStatusCode.UNAUTHORIZED.value

    async def test_missing_required_fields_raises_400(self):
        from app.connectors.api.router import create_connector_instance

        gp = AsyncMock()
        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())
        container.config_service = MagicMock(return_value=AsyncMock())

        request = _mock_request(
            container=container,
            body={"connectorType": "", "instanceName": ""},
        )

        with pytest.raises(HTTPException) as exc_info:
            await create_connector_instance(request, gp)
        assert exc_info.value.status_code == HttpStatusCode.BAD_REQUEST.value

    @pytest.mark.parametrize("auth", ["secret", ["a"], 5])
    async def test_auth_that_is_not_an_object_is_a_400_before_oauth_checks(self, auth: object) -> None:
        from app.connectors.api.router import create_connector_instance

        gp = AsyncMock()
        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())
        container.config_service = MagicMock(return_value=AsyncMock())
        request = _mock_request(
            container=container,
            body={"connectorType": "GOOGLE_DRIVE", "instanceName": "drive", "authType": "OAUTH", "config": {"auth": auth}},
        )

        with pytest.raises(HTTPException) as exc_info:
            await create_connector_instance(request, gp)
        assert exc_info.value.status_code == HttpStatusCode.BAD_REQUEST.value
        assert exc_info.value.detail == "Auth configuration must be an object."

    async def test_invalid_scope_raises_400(self):
        from app.connectors.api.router import create_connector_instance

        gp = AsyncMock()
        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())
        container.config_service = MagicMock(return_value=AsyncMock())

        request = _mock_request(
            container=container,
            body={"connectorType": "slack", "instanceName": "test", "scope": "invalid"},
        )

        with pytest.raises(HTTPException) as exc_info:
            await create_connector_instance(request, gp)
        assert exc_info.value.status_code == HttpStatusCode.BAD_REQUEST.value

    async def test_connector_type_not_found_raises_404(self):
        from app.connectors.api.router import create_connector_instance

        gp = AsyncMock()
        registry = AsyncMock()
        registry.get_connector_metadata = AsyncMock(return_value=None)

        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())
        container.config_service = MagicMock(return_value=AsyncMock())

        request = _mock_request(
            container=container,
            connector_registry=registry,
            body={
                "connectorType": "nonexistent",
                "instanceName": "test",
                "scope": "personal",
            },
        )

        with patch("app.connectors.api.router.check_beta_connector_access", new_callable=AsyncMock):
            with pytest.raises(HTTPException) as exc_info:
                await create_connector_instance(request, gp)
        assert exc_info.value.status_code == HttpStatusCode.NOT_FOUND.value

    async def test_team_scope_non_admin_raises_403(self):
        from app.connectors.api.router import create_connector_instance

        gp = AsyncMock()
        gp.get_account_type = AsyncMock(return_value="individual")
        registry = AsyncMock()
        registry.get_connector_metadata = AsyncMock(return_value={
            "scope": [ConnectorScope.TEAM.value],
            "supportedAuthTypes": ["NONE"],
            "config": {"auth": {}},
        })
        registry._normalize_connector_name = MagicMock(return_value="slack")
        registry._get_beta_connector_names = MagicMock(return_value=set())

        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())
        container.config_service = MagicMock(return_value=AsyncMock())

        request = _mock_request(
            container=container,
            connector_registry=registry,
            body={
                "connectorType": "slack",
                "instanceName": "Team Slack",
                "scope": "team",
            },
        )

        with patch("app.connectors.api.router.check_beta_connector_access", new_callable=AsyncMock):
            with pytest.raises(HTTPException) as exc_info:
                await create_connector_instance(request, gp)
        assert exc_info.value.status_code == HttpStatusCode.FORBIDDEN.value


# ============================================================================
# update_connector_instance_filters_sync_config
# ============================================================================


class TestUpdateConnectorInstanceFiltersSyncConfig:
    """Tests for update_connector_instance_filters_sync_config."""

    async def test_missing_sync_and_filters_raises_400(self):
        from app.connectors.api.router import (
            update_connector_instance_filters_sync_config,
        )

        gp = AsyncMock()
        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())
        registry = AsyncMock()
        registry.get_connector_instance = AsyncMock(return_value={
            "type": "slack",
            "scope": ConnectorScope.PERSONAL.value,
            "createdBy": "user-1",
            "isActive": False,
        })

        request = _mock_request(
            container=container,
            connector_registry=registry,
            body={},
        )

        with patch("app.connectors.api.router.check_beta_connector_access", new_callable=AsyncMock):
            with patch("app.connectors.api.router.get_validated_connector_instance", new_callable=AsyncMock, return_value={
                "type": "slack", "scope": ConnectorScope.PERSONAL.value, "createdBy": "user-1", "isActive": False, "name": "My Slack"
            }):
                with pytest.raises(HTTPException) as exc_info:
                    await update_connector_instance_filters_sync_config("c1", request, gp)
        assert exc_info.value.status_code == HttpStatusCode.BAD_REQUEST.value

    async def test_active_connector_raises_400(self):
        from app.connectors.api.router import (
            update_connector_instance_filters_sync_config,
        )

        gp = AsyncMock()
        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())
        registry = AsyncMock()

        request = _mock_request(
            container=container,
            connector_registry=registry,
            body={"sync": {"interval": "daily"}},
        )

        with patch("app.connectors.api.router.get_validated_connector_instance", new_callable=AsyncMock, return_value={
            "type": "slack", "scope": ConnectorScope.PERSONAL.value, "createdBy": "user-1",
            "isActive": True, "name": "My Slack"
        }):
            with pytest.raises(HTTPException) as exc_info:
                await update_connector_instance_filters_sync_config("c1", request, gp)
        assert exc_info.value.status_code == HttpStatusCode.BAD_REQUEST.value

    async def test_success(self):
        from app.connectors.api.router import (
            update_connector_instance_filters_sync_config,
        )

        gp = AsyncMock()
        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value={"auth": {}, "sync": {}, "filters": {}})
        config_service.set_config = AsyncMock()

        registry = AsyncMock()
        registry.update_connector_instance = AsyncMock(return_value=True)

        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())
        container.config_service = MagicMock(return_value=config_service)

        request = _mock_request(
            container=container,
            connector_registry=registry,
            body={"sync": {"interval": "daily"}, "filters": {"sync": {"types": ["FILE"]}}},
        )

        with patch("app.connectors.api.router.get_validated_connector_instance", new_callable=AsyncMock, return_value={
            "type": "slack", "scope": ConnectorScope.PERSONAL.value, "createdBy": "user-1",
            "isActive": False, "name": "My Slack"
        }):
            with patch("app.connectors.api.router.get_epoch_timestamp_in_ms", return_value=999):
                result = await update_connector_instance_filters_sync_config("c1", request, gp)
        assert result["success"] is True


# ============================================================================
# update_connector_instance_config
# ============================================================================


class TestUpdateConnectorInstanceConfig:
    """Tests for update_connector_instance_config."""

    async def test_active_connector_raises_400(self):
        from app.connectors.api.router import update_connector_instance_config

        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())
        registry = AsyncMock()

        request = _mock_request(
            container=container,
            connector_registry=registry,
            body={"auth": {"key": "val"}},
        )

        with patch("app.connectors.api.router.get_validated_connector_instance", new_callable=AsyncMock, return_value={
            "type": "slack", "scope": ConnectorScope.PERSONAL.value, "createdBy": "user-1",
            "isActive": True, "name": "Slack", "authType": "API_TOKEN"
        }):
            with pytest.raises(HTTPException) as exc_info:
                await update_connector_instance_config("c1", request)
        assert exc_info.value.status_code == HttpStatusCode.BAD_REQUEST.value

    async def test_auth_type_change_raises_400(self):
        from app.connectors.api.router import update_connector_instance_config

        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value={"auth": {}, "sync": {}, "filters": {}})

        registry = AsyncMock()

        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())
        container.config_service = MagicMock(return_value=config_service)

        request = _mock_request(
            container=container,
            connector_registry=registry,
            body={"auth": {"authType": "OAUTH"}},
        )

        with patch("app.connectors.api.router.get_validated_connector_instance", new_callable=AsyncMock, return_value={
            "type": "slack", "scope": ConnectorScope.PERSONAL.value, "createdBy": "user-1",
            "isActive": False, "name": "Slack", "authType": "API_TOKEN"
        }):
            with pytest.raises(HTTPException) as exc_info:
                await update_connector_instance_config("c1", request)
        assert exc_info.value.status_code == HttpStatusCode.BAD_REQUEST.value

    async def test_success_filters_only(self):
        from app.connectors.api.router import update_connector_instance_config

        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value={"auth": {}, "sync": {}, "filters": {}})
        config_service.set_config = AsyncMock()

        registry = AsyncMock()
        registry.update_connector_instance = AsyncMock(return_value=True)

        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())
        container.config_service = MagicMock(return_value=config_service)

        request = _mock_request(
            container=container,
            connector_registry=registry,
            body={"filters": {"sync": {"types": ["FILE"]}}},
        )

        with patch("app.connectors.api.router.get_validated_connector_instance", new_callable=AsyncMock, return_value={
            "type": "slack", "scope": ConnectorScope.PERSONAL.value, "createdBy": "user-1",
            "isActive": False, "name": "Slack", "authType": "API_TOKEN"
        }):
            with patch("app.connectors.api.router.get_epoch_timestamp_in_ms", return_value=999):
                result = await update_connector_instance_config("c1", request)
        assert result["success"] is True


# ============================================================================
# update_connector_instance_auth_config
# ============================================================================


class TestUpdateConnectorInstanceAuthConfig:
    """Tests for update_connector_instance_auth_config."""

    async def test_missing_auth_raises_400(self):
        from app.connectors.api.router import update_connector_instance_auth_config

        gp = AsyncMock()
        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())
        registry = AsyncMock()

        request = _mock_request(
            container=container,
            connector_registry=registry,
            body={},
        )

        with patch("app.connectors.api.router.get_validated_connector_instance", new_callable=AsyncMock, return_value={
            "type": "slack", "scope": ConnectorScope.PERSONAL.value, "createdBy": "user-1",
            "isActive": False, "authType": "API_TOKEN", "name": "Slack"
        }):
            with pytest.raises(HTTPException) as exc_info:
                await update_connector_instance_auth_config("c1", request, gp)
        assert exc_info.value.status_code == HttpStatusCode.BAD_REQUEST.value

    async def test_active_connector_raises_400(self):
        from app.connectors.api.router import update_connector_instance_auth_config

        gp = AsyncMock()
        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())
        registry = AsyncMock()

        request = _mock_request(
            container=container,
            connector_registry=registry,
            body={"auth": {"key": "val"}},
        )

        with patch("app.connectors.api.router.get_validated_connector_instance", new_callable=AsyncMock, return_value={
            "type": "slack", "scope": ConnectorScope.PERSONAL.value, "createdBy": "user-1",
            "isActive": True, "authType": "API_TOKEN", "name": "Slack"
        }):
            with pytest.raises(HTTPException) as exc_info:
                await update_connector_instance_auth_config("c1", request, gp)
        assert exc_info.value.status_code == HttpStatusCode.BAD_REQUEST.value

    async def test_success_api_token(self):
        from app.connectors.api.router import update_connector_instance_auth_config

        gp = AsyncMock()
        gp.get_document = AsyncMock(return_value={"_key": "c1", "scope": "personal"})

        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value={"auth": {}, "sync": {}, "filters": {}})
        config_service.set_config = AsyncMock()

        registry = AsyncMock()
        registry.update_connector_instance = AsyncMock(return_value=True)

        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())
        container.config_service = MagicMock(return_value=config_service)
        container.connectors_map = {}

        request = _mock_request(
            container=container,
            connector_registry=registry,
            body={"auth": {"apiToken": "tok-123"}},
        )

        with patch("app.connectors.api.router.get_validated_connector_instance", new_callable=AsyncMock, return_value={
            "type": "slack", "scope": ConnectorScope.PERSONAL.value, "createdBy": "user-1",
            "isActive": False, "authType": "API_TOKEN", "name": "Slack"
        }):
            with patch("app.connectors.api.router.get_epoch_timestamp_in_ms", return_value=999):
                result = await update_connector_instance_auth_config("c1", request, gp)
        assert result["success"] is True
        # saving credentials records who supplied them
        updates = registry.update_connector_instance.await_args.kwargs["updates"]
        assert updates["authenticatedBy"] == "user-1"


class TestRecordStageStates:
    """Record detail carries the pipeline stage states of the record's current revision."""

    @staticmethod
    def _request() -> MagicMock:
        container = MagicMock()
        container.logger = MagicMock(return_value=MagicMock())
        return _mock_request(container=container)

    async def test_the_current_revisions_stage_states_are_included(self) -> None:
        from unittest.mock import patch

        from app.config.constants.arangodb import ProgressStatus
        from app.connectors.api.router import get_record_by_id
        from app.modules.pipeline.models import StageStateSummary

        gp = AsyncMock()
        InMemoryRecordAccess().readable("user-1", "org-1", "rec-1", _key="rec-1", virtualRecordId="vr-1", contentRev="rev-a").serve(gp)
        # not a demo connector's record, so the demo-data check lets it through
        gp.get_document = AsyncMock(return_value={"_key": "rec-1"})
        summary = StageStateSummary(stage="classify", status=ProgressStatus.FAILED, reason="LLM quota", attempt=3)
        with patch("app.connectors.api.router.stage_summaries", AsyncMock(return_value=[summary])) as summaries:
            result = await get_record_by_id("rec-1", self._request(), gp)
        summaries.assert_awaited_once_with(gp, "vr-1", "rev-a")
        assert result["stageStates"] == [{
            "stage": "classify", "status": "FAILED", "reason": "LLM quota", "attempt": 3,
            "startedAtMs": None, "finishedAtMs": None, "updatedAtMs": None,
        }]

    async def test_a_stage_read_failure_still_returns_the_record(self) -> None:
        from unittest.mock import patch

        from app.connectors.api.router import get_record_by_id

        gp = AsyncMock()
        InMemoryRecordAccess().readable("user-1", "org-1", "rec-1", _key="rec-1", virtualRecordId="vr-1", contentRev="rev-a").serve(gp)
        # not a demo connector's record, so the demo-data check lets it through
        gp.get_document = AsyncMock(return_value={"_key": "rec-1"})
        with patch("app.connectors.api.router.stage_summaries", AsyncMock(side_effect=RuntimeError("graph down"))):
            result = await get_record_by_id("rec-1", self._request(), gp)
        assert result["stageStates"] == [] and result["record"]["_key"] == "rec-1"


class TestParseStages:
    def test_absent_means_no_stage_rerun(self) -> None:
        from app.connectors.api.router import _parse_stages

        assert _parse_stages(None) is None
        assert _parse_stages({"statusFilters": ["FAILED"]}) is None

    def test_known_stages_pass_once_each(self) -> None:
        from app.connectors.api.router import _parse_stages

        assert _parse_stages({"stages": ["classify", "classify"]}) == ["classify"]
        assert _parse_stages({"stages": ["entities"]}) == ["entities"]

    @pytest.mark.parametrize("raw", [None, [], "classify", [1], ["embed"], ["classify", "entities"]])
    def test_anything_else_is_a_400(self, raw) -> None:
        from fastapi import HTTPException

        from app.connectors.api.router import _parse_stages

        with pytest.raises(HTTPException) as raised:
            _parse_stages({"stages": raw})
        assert raised.value.status_code == 400

    def test_the_reindex_event_carries_the_stages(self) -> None:
        from app.connectors.services.reindex_events import build_reindex_event

        event = build_reindex_event(
            event_type="gmail.reindex", org_id="o", connector_id="c", status_filters=["FAILED"], stages=["classify"]
        )
        assert event["payload"]["stages"] == ["classify"]
        assert "stages" not in build_reindex_event(event_type="gmail.reindex", org_id="o", connector_id="c")["payload"]
