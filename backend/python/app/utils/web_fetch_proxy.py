"""Sending untrusted web fetches through the deployment's HTTP(S) proxy.

By default a fetch of a URL that a user, a model or a page supplied is resolved here, checked
against the blocked-address policy in ``app.utils.url_fetcher`` and connected to the checked
address, with environment proxies ignored: a proxy would resolve the name again, past the check.

``PIPESHUB_WEB_FETCH_VIA_PROXY=true`` is for networks where web traffic must leave through a
proxy (filtering, logging, TLS inspection). Those fetches are then sent through the
``HTTP_PROXY`` / ``HTTPS_PROXY`` that applies to the URL, honouring ``NO_PROXY`` the way httpx
reads them. The address check still runs where it can: a literal address, a blocked host name, or
a name that resolves here to a blocked address is refused before anything is sent. A name that
does not resolve here is left to the proxy, which then has to enforce where requests may go.

When the proxy inspects TLS, its CA goes in ``SSL_CERT_FILE`` (or ``REQUESTS_CA_BUNDLE`` /
``CURL_CA_BUNDLE``), as a bundle that also holds the public CAs.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx
from httpx._utils import URLPattern, get_environment_proxies

WEB_FETCH_PROXY_ENV = "PIPESHUB_WEB_FETCH_VIA_PROXY"
_ON_VALUES = frozenset({"true", "1", "yes", "on"})
# Checked in this order; the first that is set names the CA bundle proxied fetches verify against.
CA_BUNDLE_ENVS = ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE")
_PROXY_ENVS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")


@dataclass(frozen=True)
class WebFetchProxy:
    """The proxy one untrusted fetch goes through, and the CA bundle to verify the site with."""

    url: str
    ca_file: str | None

    @property
    def verify(self) -> str | bool:
        """What requests, httpx and curl_cffi take as ``verify``."""
        return self.ca_file or True


def web_fetch_via_proxy_enabled() -> bool:
    return os.getenv(WEB_FETCH_PROXY_ENV, "").strip().lower() in _ON_VALUES


def proxy_ca_file() -> str | None:
    for name in CA_BUNDLE_ENVS:
        value = os.getenv(name, "").strip()
        if value:
            return value
    return None


def _env_proxy_for(url: str) -> str | None:
    try:
        target = httpx.URL(url)
    except httpx.InvalidURL:
        return None
    mounts = sorted((URLPattern(pattern), proxy) for pattern, proxy in get_environment_proxies().items())
    for pattern, proxy in mounts:
        if pattern.matches(target):
            return proxy
    return None


def web_fetch_proxy(url: str) -> WebFetchProxy | None:
    """The proxy an untrusted fetch of ``url`` goes through, or None to connect directly to the
    checked address (the setting is off, or no proxy applies to ``url``)."""
    if not web_fetch_via_proxy_enabled():
        return None
    proxy = _env_proxy_for(url)
    if not proxy:
        return None
    if "://" not in proxy:
        proxy = f"http://{proxy}"
    return WebFetchProxy(proxy, proxy_ca_file())


def proxy_hosts() -> frozenset[str]:
    """The proxy hosts the deployment configured, while the setting is on. They are operator
    configuration, so connecting to them is never refused as an internal address."""
    return env_proxy_hosts() if web_fetch_via_proxy_enabled() else frozenset()


def env_proxy_hosts() -> frozenset[str]:
    """The hosts ``HTTP_PROXY``, ``HTTPS_PROXY`` and ``ALL_PROXY`` name, whatever the setting."""
    hosts: set[str] = set()
    for name in _PROXY_ENVS:
        for value in (os.getenv(name), os.getenv(name.lower())):
            if not value:
                continue
            host = urlsplit(value if "://" in value else f"http://{value}").hostname
            if host:
                hosts.add(host.lower().removesuffix("."))
    return frozenset(hosts)
