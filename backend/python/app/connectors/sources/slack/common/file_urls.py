"""Which file addresses a Slack token may be sent to.

A file object does not always describe a file Slack stores: for a remote file, Slack returns the
address the adding app registered as ``url_private``
(https://docs.slack.dev/messaging/working-with-files, "Downloading files").
"""

from typing import Any
from urllib.parse import urlsplit

# Slack's file hosts, commercial and government. Compared whole, never as a prefix or suffix.
SLACK_FILE_HOSTS = frozenset({"files.slack.com", "files.slack-gov.com"})
_HTTPS_PORT = 443


def slack_hosted_file_url(fd: dict[str, Any]) -> str | None:
    """The address to download ``fd`` from with a Slack token; None when Slack does not store the file."""
    if fd.get("is_external") or fd.get("mode") == "external":
        return None
    url = fd.get("url_private_download") or fd.get("url_private")
    if not isinstance(url, str):
        return None
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme != "https" or port not in (None, _HTTPS_PORT) or parts.username is not None:
        return None
    return url if parts.hostname in SLACK_FILE_HOSTS else None
