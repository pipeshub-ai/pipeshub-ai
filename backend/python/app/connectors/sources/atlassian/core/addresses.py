"""Address schemes of Jira issues and Confluence pages, on any site.

Neither is host-bound: Jira serves an issue at ``/browse/KEY`` and Confluence a page at
``/spaces/SPACE/pages/ID`` on Cloud and Data Center sites alike, under any host.

A Confluence page is one record at many addresses: with or without its title, its editor
(``/pages/edit-v2/ID``), its short link (``/x/TINY``) and ``/pages/viewpage.action?pageId=ID``.
All of them name the page by its id, so the page's identity is its site and id: a link that
kept an old title, or the space the page was moved from, still finds it.
"""

from __future__ import annotations

import base64
import binascii
import re
from urllib.parse import parse_qs

from app.config.constants.arangodb import Connectors
from app.connectors.core.interfaces.connector.addresses import (
    AddressParts,
    AddressScheme,
    BareKey,
    LinkTarget,
    address_parts,
    dedup,
)
from app.models.entities import RecordType

# ``.../browse/KEY-123``. Jira serves an issue at this address on every site.
_JIRA_PATH = re.compile(r"^(.*?)/browse/([A-Z][A-Z0-9_]+-\d+)/?$")
# ``.../wiki/spaces/SPACE/pages/123/Title`` and ``.../pages/edit-v2/123``. The title part changes with the page.
_CONFLUENCE_PATH = re.compile(r"^(.*?)(/spaces/[^/]+/pages/)(?:edit-v2/)?(\d+)(?:/[^/]*)?/?$")
# ``/wiki/x/AbCd`` (Cloud) or ``/confluence/x/AbCd`` (a Data Center context path): the short link, the page id in a
# base64 of its own. Only under those context paths: ``/x/<word>`` on any other site is not a page.
_CONFLUENCE_TINY = re.compile(r"^(.*?/(?:wiki|confluence))/x/([A-Za-z0-9_-]{1,11})/?$")
# ``.../wiki/pages/viewpage.action?pageId=123``.
_CONFLUENCE_VIEWPAGE = re.compile(r"^(.*?)/pages/viewpage\.action/?$")
_PAGE_ID = re.compile(r"[1-9]\d{0,18}")
# A page's identity: ``<site><context path>/pages/<id>``.
_PAGE_IDENTITY = "{base}/pages/{page_id}"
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

    def key_at(self, address: str) -> str | None:
        if not isinstance(address, str) or _BROWSE not in address:
            return None
        key = address.rsplit(_BROWSE, 1)[1].rstrip("/")
        return key if _ISSUE_KEY.fullmatch(key) else None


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


def tiny_page_id(tiny: str) -> str | None:
    """The page id a Confluence short link (``/x/TINY``) names: the id's eight little-endian bytes in base64, with
    ``-`` and ``_`` for ``/`` and ``+`` and the trailing zero bits (``A``) and padding left out."""
    try:
        raw = base64.b64decode(tiny.replace("-", "/").replace("_", "+").ljust(11, "A") + "=", validate=True)
    except (binascii.Error, ValueError):
        return None
    page_id = str(int.from_bytes(raw, "little"))
    return page_id if _PAGE_ID.fullmatch(page_id) else None


def tiny_of(page_id: str) -> str:
    """The short link (``/x/TINY``) of a page id, as its site writes it: the inverse of :func:`tiny_page_id`."""
    raw = base64.b64encode(int(page_id).to_bytes(8, "little")).decode()
    return raw.rstrip("=").rstrip("A").replace("/", "-").replace("+", "_")


def _page(parts: AddressParts) -> tuple[str, str, str | None] | None:
    """``(context path, page id, canonical path)`` of a Confluence page address; the canonical path is None for a
    form that names no space."""
    if confluence := _CONFLUENCE_PATH.match(parts.path):
        prefix, spaces, page_id = confluence.groups()
        return prefix, page_id, f"{prefix}{spaces}{page_id}"
    if tiny := _CONFLUENCE_TINY.match(parts.path):
        page_id = tiny_page_id(tiny.group(2))
        return (tiny.group(1), page_id, None) if page_id else None
    if (view := _CONFLUENCE_VIEWPAGE.match(parts.path)) and parts.query:
        ids = parse_qs(parts.query).get("pageId") or []
        if len(ids) == 1 and _PAGE_ID.fullmatch(ids[0]):
            return view.group(1), ids[0], None
    return None


class ConfluenceScheme(AddressScheme):
    family = "atlassian-confluence"
    samples = (
        "https://acme.atlassian.net/wiki/spaces/ENG/pages/12345/Release+plan",
        "https://acme.atlassian.net/wiki/spaces/ENG/pages/12345",
        "https://acme.atlassian.net/wiki/spaces/ENG/pages/edit-v2/12345",
        "https://acme.atlassian.net/wiki/x/OT",
        "https://acme.atlassian.net/wiki/pages/viewpage.action?pageId=12345",
        "https://wiki.corp.example/spaces/OPS/pages/9",
    )

    def parse(self, parts: AddressParts) -> LinkTarget | None:
        page = _page(parts)
        if page is None:
            return None
        prefix, page_id, canonical = page
        if canonical is None:
            canonical = f"{prefix}/pages/viewpage.action?pageId={page_id}"
        url = f"{parts.origin}{canonical}"
        as_pasted = f"{parts.origin}{parts.path.rstrip('/')}"
        return LinkTarget(url, dedup([as_pasted, url]), RecordType.CONFLUENCE_PAGE)

    def identity(self, target: LinkTarget) -> str:
        parts = address_parts(target.url)
        page = _page(parts) if parts is not None else None
        if page is None:
            return target.url
        return _PAGE_IDENTITY.format(base=f"{parts.origin}{page[0]}", page_id=page[1])

    def also_served_at(self, target: LinkTarget) -> tuple[str, ...]:
        """The page's short link on a site served at the root or under a context path other than ``/wiki`` and
        ``/confluence``: this scheme reads only those, so the page publishes the short link it has elsewhere."""
        parts = address_parts(target.url)
        page = _page(parts) if parts is not None else None
        # The short link holds eight bytes and reads back no leading zero (``tiny_page_id``): another id has none.
        if page is None or not _PAGE_ID.fullmatch(page[1]):
            return ()
        short = f"{page[0]}/x/{tiny_of(page[1])}"
        if _CONFLUENCE_TINY.match(short):
            return ()
        return (f"{parts.origin}{short}",)
