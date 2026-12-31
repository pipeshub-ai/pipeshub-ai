"""A Slack token goes to Slack's own file hosts and nowhere else."""

import pytest

from app.connectors.sources.slack.common.file_urls import slack_hosted_file_url

HOSTED = "https://files.slack.com/files-pri/T0-F0/download/a.pdf"


@pytest.mark.parametrize("fd", [
    {"url_private_download": HOSTED},
    {"url_private": HOSTED, "is_external": False, "mode": "hosted"},
    {"url_private": "https://FILES.slack.com:443/f"},
    {"url_private": "https://files.slack-gov.com/f"},
])
def test_a_file_slack_stores_is_downloaded_from_its_address(fd: dict) -> None:
    assert slack_hosted_file_url(fd) == (fd.get("url_private_download") or fd["url_private"])


@pytest.mark.parametrize("fd", [
    {},
    {"url_private": None},
    {"url_private": ["https://files.slack.com/f"]},
    {"url_private": HOSTED, "is_external": True},
    {"url_private": HOSTED, "mode": "external"},
    {"url_private": "https://docs.example.com/f"},
    {"url_private": HOSTED, "url_private_download": "https://docs.example.com/f"},
    {"url_private": "http://files.slack.com/f"},
    {"url_private": "https://files.slack.com:8443/f"},
    {"url_private": "https://files.slack.com:port/f"},
    {"url_private": "https://files.slack.com.example.com/f"},
    {"url_private": "https://notfiles.slack.com/f"},
    {"url_private": "https://files.slack.com@example.com/f"},
    {"url_private": "https://user@files.slack.com/f"},
    {"url_private": "https://example.com/https://files.slack.com/f"},
    {"url_private": "https://[files.slack.com/f"},
    {"url_private": "//files.slack.com/f"},
])
def test_any_other_address_is_not_downloaded(fd: dict) -> None:
    assert slack_hosted_file_url(fd) is None
