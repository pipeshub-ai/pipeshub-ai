"""Address schemes of Jira issues and Confluence pages, on any site.

Neither is host-bound: Jira serves an issue at ``/browse/KEY`` and Confluence a page at
``/spaces/SPACE/pages/ID`` on Cloud and Data Center sites alike, under any host.
"""

from __future__ import annotations

import re

from app.config.constants.arangodb import Connectors
from app.connectors.core.interfaces.connector.addresses import (
    AddressParts,
    AddressScheme,
    BareKey,
    LinkTarget,
    dedup,
)
from app.models.entities import RecordType

# ``.../browse/KEY-123``. Jira serves an issue at this address on every site.
_JIRA_PATH = re.compile(r"^(.*?)/browse/([A-Z][A-Z0-9_]+-\d+)/?$")
# ``.../wiki/spaces/SPACE/pages/123/Title``. The title part changes with the page.
_CONFLUENCE_PATH = re.compile(r"^(.*?/spaces/[^/]+/pages/\d+)(?:/[^/]*)?/?$")
# A Jira issue key: project key, a dash, the number. Not preceded by a letter, digit,
# "/" or "-", so the key inside ".../browse/PA-1" (an address) or "X-PA-1" is not read
# again on its own.
_ISSUE_KEY = re.compile(r"(?<![A-Za-z0-9_/\-])([A-Z][A-Z0-9_]{1,9}-[1-9]\d{0,6})(?![A-Za-z0-9_\-])")
_BROWSE = "/browse/"

JIRA_CONNECTOR_TYPES = (
    Connectors.JIRA.value,
    Connectors.JIRA_PERSONAL.value,
    Connectors.JIRA_CLOUD_PERSONAL.value,
    Connectors.JIRA_DATA_CENTER.value,
    Connectors.JIRA_DATA_CENTER_PERSONAL.value,
)
CONFLUENCE_CONNECTOR_TYPES = (
    Connectors.CONFLUENCE.value,
    Connectors.CONFLUENCE_DATA_CENTER.value,
    Connectors.CONFLUENCE_DATA_CENTER_PERSONAL.value,
)


class JiraIssueKey(BareKey):
    pattern = _ISSUE_KEY

    def address_at(self, site: str, key: str) -> str:
        return f"{site}{_BROWSE}{key}"

    def site_of(self, address: str) -> str | None:
        if not isinstance(address, str) or _BROWSE not in address:
            return None
        return address.rsplit(_BROWSE, 1)[0]

    def is_on_site(self, address: str, site: str) -> bool:
        return address.startswith(site + _BROWSE)


class JiraScheme(AddressScheme):
    family = "atlassian-jira"
    samples = (
        "https://acme.atlassian.net/browse/PA-1718",
        "https://jira.corp.example/jira/browse/OPS-9?x=1",
    )
    bare_key = JiraIssueKey()

    def parse(self, parts: AddressParts) -> LinkTarget | None:
        jira = _JIRA_PATH.match(parts.path)
        if not jira:
            return None
        prefix, key = jira.groups()
        browse = f"{parts.origin}{prefix}{_BROWSE}{key}"
        return LinkTarget(browse, dedup([browse]), RecordType.TICKET)


class ConfluenceScheme(AddressScheme):
    family = "atlassian-confluence"
    samples = (
        "https://acme.atlassian.net/wiki/spaces/ENG/pages/12345/Release+plan",
        "https://wiki.corp.example/spaces/OPS/pages/9",
    )

    def parse(self, parts: AddressParts) -> LinkTarget | None:
        confluence = _CONFLUENCE_PATH.match(parts.path)
        if not confluence:
            return None
        page = f"{parts.origin}{confluence.group(1)}"
        as_pasted = f"{parts.origin}{parts.path.rstrip('/')}"
        return LinkTarget(page, dedup([as_pasted, page]), RecordType.CONFLUENCE_PAGE)
