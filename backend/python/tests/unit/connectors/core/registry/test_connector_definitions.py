"""
Tests for connector registry definitions in app.connectors.core.registry.connector.

Covers instantiation and connect() for all connector classes:
- SlackConnector
- CalendarConnector
- MeetConnector
- DocsConnector
- SheetsConnector
- FormsConnector
- SlidesConnector
- AirtableConnector
- LinearConnector
"""

from unittest.mock import patch

import pytest

from app.connectors.core.factory.connector_factory import ConnectorFactory
from app.connectors.core.registry.connector import (
    AirtableConnector,
    CalendarConnector,
    DocsConnector,
    FormsConnector,
    LinearConnector,
    MeetConnector,
    SheetsConnector,
    SlackConnector,
    SlidesConnector,
)


@pytest.mark.parametrize("name", sorted(ConnectorFactory.list_beta_connectors()))
def test_a_beta_connector_answers_what_the_setup_routes_ask(name: str) -> None:
    cls = ConnectorFactory.list_beta_connectors()[name]
    assert cls.auth_config_problems({}, public_only=True) == []
    assert cls.auth_save_problem({}, None, public_only=True) is None
    assert cls.sync_filter_problems({}) == []
    assert cls.config_action_items({}) is None
    assert cls.supports_connection_check() is False


class TestSlackConnector:
    def test_init(self):
        c = SlackConnector()
        assert c.name == "Slack"

    def test_connect(self, capsys):
        c = SlackConnector()
        result = c.connect()
        assert result is True
        captured = capsys.readouterr()
        assert "Connecting to Slack" in captured.out


class TestCalendarConnector:
    def test_init(self):
        c = CalendarConnector()
        assert c.name == "Calendar"

    def test_connect(self, capsys):
        c = CalendarConnector()
        result = c.connect()
        assert result is True
        captured = capsys.readouterr()
        assert "Connecting to Calendar" in captured.out


class TestMeetConnector:
    def test_init(self):
        c = MeetConnector()
        assert c.name == "Meet"

    def test_connect(self, capsys):
        c = MeetConnector()
        result = c.connect()
        assert result is True
        captured = capsys.readouterr()
        assert "Connecting to Meet" in captured.out


class TestDocsConnector:
    def test_init(self):
        c = DocsConnector()
        assert c.name == "Docs"

    def test_connect(self, capsys):
        c = DocsConnector()
        result = c.connect()
        assert result is True
        captured = capsys.readouterr()
        assert "Connecting to Docs" in captured.out


class TestSheetsConnector:
    def test_init(self):
        c = SheetsConnector()
        assert c.name == "Sheets"

    def test_connect(self, capsys):
        c = SheetsConnector()
        result = c.connect()
        assert result is True
        captured = capsys.readouterr()
        assert "Connecting to Sheets" in captured.out


class TestFormsConnector:
    def test_init(self):
        c = FormsConnector()
        assert c.name == "Forms"

    def test_connect(self, capsys):
        c = FormsConnector()
        result = c.connect()
        assert result is True
        captured = capsys.readouterr()
        assert "Connecting to Forms" in captured.out


class TestSlidesConnector:
    def test_init(self):
        c = SlidesConnector()
        assert c.name == "Slides"

    def test_connect(self, capsys):
        c = SlidesConnector()
        result = c.connect()
        assert result is True
        captured = capsys.readouterr()
        assert "Connecting to Slides" in captured.out


class TestAirtableConnector:
    def test_init(self):
        c = AirtableConnector()
        assert c.name == "Airtable"

    def test_connect(self, capsys):
        c = AirtableConnector()
        result = c.connect()
        assert result is True
        captured = capsys.readouterr()
        assert "Connecting to Airtable" in captured.out


class TestLinearConnector:
    def test_init(self):
        c = LinearConnector()
        assert c.name == "Linear"

    def test_connect(self, capsys):
        c = LinearConnector()
        result = c.connect()
        assert result is True
        captured = capsys.readouterr()
        assert "Connecting to Linear" in captured.out


