"""A toolset instance without a required server setting (a Data Center base URL) is refused at create."""

import pytest
from fastapi import HTTPException

from app.api.routes import toolsets

DATA_CENTER_FIELDS = [
    {"name": "baseUrl", "displayName": "Base URL", "fieldType": "URL", "required": True, "usage": "CONFIGURE"},
    {"name": "apiToken", "displayName": "Personal Access Token", "required": True, "usage": "AUTHENTICATE"},
]


@pytest.fixture
def fields(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    declared = list(DATA_CENTER_FIELDS)
    monkeypatch.setattr(toolsets, "_declared_schema_fields", lambda _request, _type, _auth: declared)
    return declared


@pytest.mark.parametrize("settings", [{}, {"baseUrl": ""}, {"baseUrl": "   "}])
def test_a_missing_base_url_is_refused(fields, settings) -> None:
    with pytest.raises(HTTPException) as caught:
        toolsets._refuse_missing_settings(None, "jiradatacenter", "API_TOKEN", settings)
    assert caught.value.status_code == 400
    assert caught.value.detail == "Missing required settings: Base URL."


def test_a_base_url_without_credentials_is_kept(fields) -> None:
    toolsets._refuse_missing_settings(None, "jiradatacenter", "API_TOKEN", {"baseUrl": "https://jira.example.com"})


DATABASE_FIELDS = [
    {"name": "host", "displayName": "Host", "fieldType": "TEXT", "required": True, "usage": "CONFIGURE"},
    {"name": "port", "displayName": "Port", "fieldType": "TEXT", "required": True, "usage": "CONFIGURE"},
]


def test_a_database_without_a_host_is_refused(fields) -> None:
    fields[:] = DATABASE_FIELDS
    with pytest.raises(HTTPException) as caught:
        toolsets._refuse_missing_settings(None, "redshift", "BASIC_AUTH", {"port": "5439"})
    assert caught.value.detail == "Missing required settings: Host."


@pytest.mark.parametrize(
    ("toolset_type", "settings"),
    [
        ("mariadb", {"host": "db.example.com"}),
        ("mariadb", {"hostname": "db.example.com"}),
        ("redshift", {"endpoint": "db.example.com"}),
    ],
)
def test_a_database_left_on_its_default_port_is_kept(fields, toolset_type, settings) -> None:
    fields[:] = DATABASE_FIELDS
    toolsets._refuse_missing_settings(None, toolset_type, "BASIC_AUTH", settings)


def test_a_name_only_another_client_reads_does_not_count(fields) -> None:
    fields[:] = DATABASE_FIELDS
    with pytest.raises(HTTPException):
        toolsets._refuse_missing_settings(None, "mariadb", "BASIC_AUTH", {"endpoint": "db.example.com"})


def test_oauth_and_defaulted_fields_are_not_checked(fields) -> None:
    toolsets._refuse_missing_settings(None, "jiradatacenter", "OAUTH", {})
    fields[0] = {**fields[0], "defaultValue": "https://jira.example.com"}
    toolsets._refuse_missing_settings(None, "jiradatacenter", "API_TOKEN", {})
