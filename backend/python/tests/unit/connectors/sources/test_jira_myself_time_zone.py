"""The time zone Jira reports for the account is vendor input: a bad value falls back to UTC and is never logged."""

import logging
import types

import pytest

from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.sources.atlassian.jira_cloud.connector import JiraConnector
from tests.support.log_capture import assert_not_logged
from tests.support.time_zones import BAD_ZONE_NAMES, NON_STRING_ZONES


def _profile(tz: object) -> types.SimpleNamespace:
    conn = types.SimpleNamespace(
        logger=logging.getLogger("jira.myself.tz"), _jql_timezone=None, _jql_timezone_known=False,
        _authenticated_jira_email=None, _authenticated_jira_account_id=None,
    )
    conn._safe_json_parse = lambda resp, label: {"emailAddress": "a@b.c", "accountId": "1", "timeZone": tz}
    JiraConnector._cache_authenticated_jira_profile(conn, types.SimpleNamespace(status=HttpStatusCode.OK.value))
    return conn


def test_a_real_zone_is_used() -> None:
    conn = _profile("Europe/Paris")
    assert conn._jql_timezone_known is True
    assert conn._jql_timezone.key == "Europe/Paris"


@pytest.mark.parametrize("bad", [*BAD_ZONE_NAMES, *NON_STRING_ZONES], ids=lambda v: repr(v)[:30])
def test_a_bad_zone_is_unknown_and_not_logged(bad: object, caplog) -> None:
    with caplog.at_level(logging.DEBUG):
        conn = _profile(bad)
    assert conn._jql_timezone_known is False
    assert_not_logged(caplog.records, "passwd", "Not/AZone", "AAAA", "Mars")
