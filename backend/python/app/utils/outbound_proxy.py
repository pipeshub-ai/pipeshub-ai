"""One place that turns a deployment's forward proxy and private CA into process settings.

Without ``PIPESHUB_HTTP_PROXY`` / ``PIPESHUB_HTTPS_PROXY`` the standard variables do what they always
did: nothing is rewritten and no further client is routed; one log line says which traffic does not use
them. With either set, every client uses the proxy, this deployment's services, stores and the cloud
metadata addresses are reached directly, and a bad value stops the start. A usable standard variable still
counts for the scheme that has no ``PIPESHUB_*`` value; an unusable one is ignored.

``PIPESHUB_CA_CERT_FILE`` works with or without a proxy. ``python -m app.utils.outbound_proxy`` prints
the resulting variables for process_monitor.sh, which hands them to the Node services (Node reads
``NODE_USE_ENV_PROXY`` only at start-up).
"""

from __future__ import annotations

import hashlib
import ipaddress
import logging
import os
import re
import ssl
import sys
import tempfile
import urllib.request
from typing import TYPE_CHECKING
from urllib.parse import unquote, urlsplit

if TYPE_CHECKING:
    from collections.abc import MutableMapping
    from urllib.parse import SplitResult

logger = logging.getLogger(__name__)

_PROXY_NAMES = ("HTTP_PROXY", "HTTPS_PROXY")
_STANDARD_SPELLINGS = ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy")
# Where cloud SDKs fetch the machine's or workload's credentials. A proxy would answer with its own.
_METADATA_HOSTS = (
    "169.254.169.254", "fd00:ec2::254",  # AWS EC2, Google and Azure instance metadata
    "169.254.170.2",  # AWS ECS task credentials
    "169.254.170.23", "fd00:ec2::23",  # AWS EKS Pod Identity
    "fd20:ce::254", "metadata.google.internal", "metadata.goog",  # Google
    "metadata.google.internal.", "metadata.goog.",  # as some Google libraries spell them
    "100.100.100.200",  # Alibaba Cloud
)
_LOCAL_HOSTS = (
    "localhost", "127.0.0.1", "::1", "host.docker.internal", ".svc", ".cluster.local", *_METADATA_HOSTS,
)
# The characters RFC 3986 allows in "user:password"; anything else has to be percent-encoded.
_USERINFO = re.compile(r"(?:[A-Za-z0-9._~!$&'()*+,;=:-]|%[0-9A-Fa-f]{2})*")
_HOST_PORT = re.compile(r"(?:[A-Za-z0-9._-]+|\[[0-9A-Fa-f:.]+\])(?::[0-9]+)?")
# Variables that name this deployment's own services and stores. An explicit list: a suffix match on
# *_URL would also send public services past the proxy.
_INTERNAL_VARS = (
    "MONGO_URI", "REDIS_HOST", "REDIS_URL", "REDIS_CACHE_URL", "REDIS_CLUSTER_ENDPOINTS",
    "NEO4J_URI", "ARANGO_URL", "QDRANT_HOST", "OPENSEARCH_HOST", "POSTGRES_HOST",
    "KAFKA_BROKERS", "ETCD_URL", "ETCD_HOST", "CELERY_BROKER_URL", "CELERY_RESULT_BACKEND",
    "DOCKER_HOST", "KUBERNETES_SERVICE_HOST",
    "QUERY_BACKEND", "CONNECTOR_BACKEND", "INDEXING_BACKEND", "DOCLING_BACKEND", "PARSING_BACKEND",
    "EXTRACTION_BACKEND", "SANDBOX_BROKER_BACKEND", "EGRESS_PROXY_CONTROL_BACKEND",
    "MODEL_GATEWAY_BACKEND", "TOOL_GATEWAY_BACKEND",
    "PARSING_SERVICE_URL", "EXTRACTION_SERVICE_URL", "DOCLING_SERVICE_URL", "EMBEDDING_SERVER_URL",
    "RERANKER_URL", "PIPESHUB_LOCAL_LLM_URL", "PIPESHUB_NODE_ENDPOINT", "HARNESS_TOOL_GATEWAY_URL",
    "AGENT_HARNESS_STATE_URL",
)
_PG_URL = re.compile(r"^PG_\w*URL$")
# Any other variable naming a server: exempt when the host can only be on this deployment's network.
_SERVER_VAR = re.compile(r"_(URL|URI|HOST|BACKEND|BROKERS|ENDPOINT|ENDPOINTS|NODES)(_S3)?$")
# Libraries that keep their own CA setting instead of SSL_CERT_FILE.
_CA_ALIASES = ("REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "HTTPLIB2_CA_CERTS", "GRPC_DEFAULT_SSL_ROOTS_FILE_PATH")


def _hosts_in(value: str) -> list[str]:
    # The last "@" ends the credentials. Cut them off before splitting a host list on commas: a
    # password may hold one, and no part of it may be read as a host.
    scheme, separator, rest = value.partition("://")
    hosts = []
    for item in (rest if separator else scheme).rsplit("@", 1)[-1].split(","):
        try:
            host = urlsplit("//" + item.strip()).hostname
        except ValueError:
            continue
        if host:
            hosts.append(host)
    return hosts


def is_internal_name(host: str) -> bool:
    """A bare service name (``searxng``), a cluster name or a private address: nothing a forward proxy reaches."""
    try:
        return not ipaddress.ip_address(host).is_global
    except ValueError:
        return "." not in host or host.endswith((".svc", ".cluster.local"))


def _listed_hosts(env: MutableMapping[str, str], machine: frozenset[str]) -> list[str]:
    """The exclusions the operator listed, in the one form every client reads."""
    entries: list[str] = []
    for name in ("NO_PROXY", "no_proxy", "PIPESHUB_NO_PROXY"):
        raw = env.get(name, "")
        for position, item in enumerate(re.split(r"[,\s]+", raw), start=1):
            entry = item.lower()
            if entry == "*":
                entries.append(entry)
                continue
            entry = entry.removeprefix("*") if entry.startswith("*.") else entry
            entry = entry.rstrip(".")
            # httpx refuses a bracketed IPv6 entry and then fails every request it builds.
            while entry.startswith("[") and entry.endswith("]"):
                entry = entry[1:-1]
            if not entry:
                continue
            if _unparsable(entry):
                logger.warning("%s: entry %d is left out: it is not a host name, address or range", name, position)
                continue
            entry = _as_ascii(entry)
            if not _httpx_reads(entry):
                logger.warning(
                    "%s: entry %d is left out: not every client can be built with it. List an IPv6 address "
                    "without brackets, port or range.", name, position,
                )
                continue
            _warn_if_not_understood(name, raw, position, entry)
            entries.append(entry)
            # httplib2 treats a bare domain as that one host; the others include its subdomains. A host added
            # for this deployment comes back in NO_PROXY the next time, and gets no subdomains then either.
            if "." in entry.strip(".") and not entry.startswith(".") and not set(entry) & set(":/*") \
                    and not entry.replace(".", "").isdigit() and (name == "PIPESHUB_NO_PROXY" or entry not in machine):
                entries.append(f".{entry}")
    return entries


def _as_ascii(entry: str) -> str:
    """A non-ASCII domain in the form clients send and compare (IDNA 2008; Python's codec is 2003, to which
    ``straße`` is ``strasse``). One that has no such form is returned as it is, and then left out."""
    if entry.isascii():
        return entry
    import idna

    try:
        return ".".join(
            label if label.isascii() else idna.encode(label, uts46=True).decode() for label in entry.split(".")
        )
    except UnicodeError:
        return entry


def _httpx_reads(entry: str) -> bool:
    """Whether httpx can build a client with *entry* in NO_PROXY. If it cannot, every client it builds fails."""
    from httpx import InvalidURL
    from httpx._utils import URLPattern, is_ipv4_hostname, is_ipv6_hostname

    if "://" in entry or entry == "localhost" or is_ipv4_hostname(entry):
        pattern = entry if "://" in entry else f"all://{entry}"
    else:
        pattern = f"all://[{entry}]" if is_ipv6_hostname(entry) else f"all://*{entry}"
    try:
        URLPattern(pattern)
    except (InvalidURL, ValueError):
        return False
    return True


def _unparsable(entry: str) -> bool:
    """Part of a URL, most likely pasted by mistake: clients that cannot parse it fail every request and
    quote it, password included."""
    if "://" in entry or "@" in entry:
        return True
    if ":" not in entry or re.fullmatch(r"[^:/]+:[0-9]+|\[.+\](:[0-9]+)?", entry):
        return False
    try:
        ipaddress.ip_network(entry, strict=False)
    except ValueError:
        return True
    return False


def _warn_if_not_understood(name: str, raw: str, position: int, entry: str) -> None:
    if "/" in entry:
        problem = "address ranges are not understood by every client; list host names or addresses"
    elif "*" in entry:
        problem = "a * works only alone, or as *.domain"
    elif re.search(r"(^[^:]+|\]):[0-9]+$", entry):
        problem = "not every client understands a port here; list the host without it"
    else:
        return
    # A proxy URL pasted here by mistake carries a password, which splitting can cut anywhere.
    shown = f"entry {position}" if "@" in raw or "://" in raw else repr(entry)
    logger.warning("%s: %s: %s", name, shown, problem)


def _machine_hosts(env: MutableMapping[str, str]) -> frozenset[str]:
    """This server, the metadata addresses, and the deployment's own services and stores."""
    hosts = list(_LOCAL_HOSTS)
    for name, value in env.items():
        if name in _INTERNAL_VARS or _PG_URL.match(name):
            hosts.extend(_hosts_in(value))
        elif _SERVER_VAR.search(name):
            hosts.extend(h for h in _hosts_in(value) if is_internal_name(h))
    # In the forms an earlier result is read back in (without a trailing dot), so reading it adds nothing.
    forms = (form for host in map(_as_ascii, hosts) for form in (host, host.rstrip(".")))
    return frozenset(form for form in forms if form and _httpx_reads(form))


def _no_proxy(env: MutableMapping[str, str]) -> str:
    machine = _machine_hosts(env)
    entries = _listed_hosts(env, machine)
    # "*" turns the proxy off only as the whole value: with anything beside it some clients ignore it.
    if "*" in entries:
        return "*"
    # Sorted: applying the settings to their own result gives the same value.
    return ",".join(sorted({*entries, *machine}))


def _read(path: str) -> str:
    with open(path, encoding="ascii", errors="ignore") as f:
        return f.read()


def _public_roots_file() -> str:
    """``SSL_CERT_FILE`` replaces the default roots rather than adding to them, so a bundle needs them."""
    path = ssl.get_default_verify_paths().cafile
    if path:
        return path
    try:
        import certifi
    except ImportError as e:
        raise ValueError("No public root certificates found to add PIPESHUB_CA_CERT_FILE to; set SSL_CERT_FILE") from e
    return certifi.where()


def _bundle_directory() -> str:
    try:
        return tempfile.gettempdir()
    except FileNotFoundError:
        return os.path.expanduser("~")  # a read-only root without a /tmp volume


def _with_ca(base_file: str, custom: str) -> str:
    """The certificates in *base_file* plus *custom*; *base_file* itself when it already holds them."""
    base = _read(base_file)
    if custom.strip() in base:
        return base_file
    merged = f"{base}\n{custom}"
    # Named by content and renamed into place: processes starting together share one complete file.
    digest = hashlib.sha256(merged.encode()).hexdigest()[:16]
    directory = _bundle_directory()
    path = os.path.join(directory, f"pipeshub-ca-{os.getuid()}-{digest}.pem")
    fd, partial = tempfile.mkstemp(prefix="pipeshub-ca-", suffix=".part", dir=directory)
    with os.fdopen(fd, "w", encoding="ascii") as out:
        out.write(merged)
    os.chmod(partial, 0o644)
    os.replace(partial, path)
    return path


def _parse_proxy(value: str) -> SplitResult | None:
    """*value* split into its parts when every client reads it the same way, else None."""
    if any(c.isspace() or not c.isprintable() for c in value):
        return None
    try:
        parts = urlsplit(value)
        userinfo, _, host_port = parts.netloc.rpartition("@")
        if not _USERINFO.fullmatch(userinfo) or not _HOST_PORT.fullmatch(host_port):
            return None
        # requests sends the credentials as latin-1; an escape it cannot decode fails with them in the error.
        unquote(userinfo, errors="strict").encode("latin-1")
        port = parts.port
    except ValueError:
        return None  # the message quotes the value, which can hold a password
    if parts.scheme != "http" or port == 0 or parts.path not in ("", "/") or parts.query or parts.fragment:
        return None
    return parts


def _completed(value: str) -> str | None:
    """A standard proxy value with the scheme and port clients assume, or None if it cannot be used."""
    if "://" not in value:
        if "." not in value and ":" not in value:
            return None  # a word such as "none" or "false"
        value = f"http://{value}"
    parts = _parse_proxy(value)
    if parts is None:
        return None
    return value if parts.port else f"{value.rstrip('/')}:80"


def managed(env: MutableMapping[str, str]) -> bool:
    """Whether a ``PIPESHUB_*`` proxy is set, which hands this module the whole proxy configuration."""
    return any((env.get(f"PIPESHUB_{name}") or "").strip() for name in _PROXY_NAMES)


# Values that say "no proxy" rather than name one.
_NO_PROXY_WORDS = frozenset({"0", "direct", "false", "no", "none", "null", "off"})


def _managed_proxies(env: MutableMapping[str, str]) -> dict[str, str]:
    """The value of each proxy variable, in both spellings."""
    out: dict[str, str] = {}
    for name in _PROXY_NAMES:
        value = (env.get(f"PIPESHUB_{name}") or "").strip()
        if not value:
            continue
        parts = _parse_proxy(value)
        if parts is None or not parts.port:
            raise ValueError(
                f"PIPESHUB_{name} must be a proxy URL of the form http://[user:password@]host:port, with the "
                "port. https:// and socks5:// proxies are not supported (HTTPS traffic still goes through an "
                "http:// proxy encrypted), and characters other than letters, digits and - . _ ~ ! $ & ' ( ) "
                "* + , ; = in a user name or password must be percent-encoded."
            )
        out[name] = out[name.lower()] = value
    # Schemes with no proxy of their own, which ALL_PROXY therefore serves.
    uncovered = [
        name for name in _PROXY_NAMES
        if name not in out and not any((env.get(s) or "").strip() for s in (name, name.lower()))
    ]
    for name in (*_PROXY_NAMES, "ALL_PROXY"):
        if name in out:
            continue
        # Clients read the lower-case spelling first.
        source = next((s for s in (name.lower(), name) if (env.get(s) or "").strip()), None)
        if source is None:
            continue
        full = _completed(env[source].strip())
        if full is None:
            serves = [name] if name in _PROXY_NAMES else uncovered
            if serves and env[source].strip().lower() not in _NO_PROXY_WORDS:
                raise ValueError(
                    f"{source} is not a proxy URL every client can use, and PIPESHUB_{serves[0]} is not set: "
                    f"ignoring it would send that traffic past your proxy. Set PIPESHUB_{serves[0]} as "
                    f"http://[user:password@]host:port, or unset {source}."
                )
            logger.warning(
                "%s is ignored: it is not a proxy URL every client can use. "
                "Write it as http://[user:password@]host:port.", source,
            )
        out[name] = out[name.lower()] = full or ""
    # Node and aiohttp do not read ALL_PROXY: the schemes it serves are named for them. A scheme cleared
    # above is one of them, as it would be when these settings are applied again.
    if fallback := out.get("ALL_PROXY"):
        for name in (n for n in _PROXY_NAMES if not out.get(n)):
            out[name] = out[name.lower()] = fallback
    return out


def botocore_verify(verify: bool) -> bool | str:  # noqa: FBT001
    """The ``verify`` to hand a botocore client. With a custom CA it is the merged bundle: True would mean
    certifi alone, and None would let ``AWS_CA_BUNDLE`` or a profile's ``ca_bundle`` replace the bundle."""
    if verify and (os.environ.get("PIPESHUB_CA_CERT_FILE") or "").strip():
        return os.environ.get("SSL_CERT_FILE") or verify
    return verify


def _added_to(name: str, existing: str | None, custom: str, bundle: str) -> str:
    if not existing:
        return bundle
    try:
        return _with_ca(existing, custom)
    except OSError:
        logger.warning("%s cannot be read as a certificate file; using PIPESHUB_CA_CERT_FILE and the public roots", name)
        return bundle


def settings(env: MutableMapping[str, str]) -> dict[str, str]:
    """The variables to add or change in *env*; empty when neither a proxy nor a CA is configured."""
    out: dict[str, str] = {}

    ca_file = (env.get("PIPESHUB_CA_CERT_FILE") or "").strip()
    if ca_file:
        try:
            custom = _read(ca_file)
        except OSError as e:
            # Not the error's own message: it quotes the path.
            raise ValueError(f"PIPESHUB_CA_CERT_FILE cannot be read ({e.strerror or type(e).__name__}).") from None
        # Refuses a file that is not a PEM certificate rather than starting without the CA.
        ssl.create_default_context(cadata=custom)
        bundle = out["SSL_CERT_FILE"] = _with_ca(env.get("SSL_CERT_FILE") or _public_roots_file(), custom)
        # Node adds this file to its built-in roots; keep what an earlier setting already trusts.
        extra = env.get("NODE_EXTRA_CA_CERTS")
        out["NODE_EXTRA_CA_CERTS"] = _with_ca(extra, custom) if extra else ca_file
        # A library's own CA setting keeps what it already trusts.
        merged = {alias: _added_to(alias, env.get(alias), custom, bundle) for alias in _CA_ALIASES}
        # requests reads CURL_CA_BUNDLE only while REQUESTS_CA_BUNDLE, set here, is not.
        if not env.get("REQUESTS_CA_BUNDLE"):
            merged["REQUESTS_CA_BUNDLE"] = merged["CURL_CA_BUNDLE"]
        out.update(merged)

    if managed(env):
        out.update(_managed_proxies(env))
        out["NO_PROXY"] = out["no_proxy"] = _no_proxy(env)
        out["NODE_USE_ENV_PROXY"] = "1"
    return {k: v for k, v in out.items() if env.get(k) != v}


def _trust_env_by_default() -> None:
    """aiohttp alone ignores the proxy variables unless asked. A session that passes ``trust_env``
    keeps its own choice. So does one whose connector has its own resolver (or none, as a Unix
    socket): such a resolver is an address check, which a proxy would bypass."""
    import aiohttp

    original = aiohttp.ClientSession.__init__
    if getattr(original, "_pipeshub_env_proxy", False):
        return

    def __init__(self: aiohttp.ClientSession, *args: object, **kwargs: object) -> None:
        connector = kwargs.get("connector")
        if connector is None or getattr(connector, "_resolver_owner", False):
            kwargs.setdefault("trust_env", True)
        original(self, *args, **kwargs)  # type: ignore[arg-type]

    __init__._pipeshub_env_proxy = True  # type: ignore[attr-defined]
    aiohttp.ClientSession.__init__ = __init__  # type: ignore[method-assign]


def _keep_proxy_password_out_of_errors() -> None:
    """aiohttp's errors carry the request's headers, ``Proxy-Authorization`` included, and show them in
    ``repr()``. It is dropped from the record the errors and responses are built from."""
    import aiohttp
    from multidict import CIMultiDict, CIMultiDictProxy

    original = aiohttp.ClientRequest.request_info
    if getattr(original.fget, "_pipeshub_masked", False):
        return

    def request_info(self: aiohttp.ClientRequest) -> aiohttp.RequestInfo:
        info = original.fget(self)  # type: ignore[misc]
        if "Proxy-Authorization" not in info.headers:
            return info
        headers = CIMultiDict(info.headers)
        headers.popall("Proxy-Authorization")
        return info._replace(headers=CIMultiDictProxy(headers))

    request_info._pipeshub_masked = True  # type: ignore[attr-defined]
    aiohttp.ClientRequest.request_info = property(request_info)  # type: ignore[misc,assignment]


def _keep_botocore_direct() -> None:
    """botocore matches ``NO_PROXY`` against ``[address]`` for IPv6, which no other client accepts, so
    its own exclusions miss the IPv6 metadata addresses."""
    from botocore.httpsession import ProxyConfiguration

    original = ProxyConfiguration.proxy_url_for
    if getattr(original, "_pipeshub_direct", False):
        return

    def proxy_url_for(self: ProxyConfiguration, url: str) -> str | None:
        host = urlsplit(url).hostname or ""
        if host in _METADATA_HOSTS or (":" in host and urllib.request.proxy_bypass_environment(host)):
            return None
        return original(self, url)

    proxy_url_for._pipeshub_direct = True  # type: ignore[attr-defined]
    ProxyConfiguration.proxy_url_for = proxy_url_for  # type: ignore[method-assign]


def _decode_httplib2_proxy_credentials() -> None:
    """httplib2 (Google API clients) sends a user name and password as the URL writes them, percent-encoded;
    every other client decodes them first."""
    import httplib2

    original = httplib2.proxy_info_from_url
    if getattr(original, "_pipeshub_decoded", False):
        return

    def proxy_info_from_url(url: str, method: str = "http", noproxy: str | None = None) -> httplib2.ProxyInfo:
        info = original(url, method, noproxy)
        info.proxy_user = info.proxy_user and unquote(info.proxy_user)
        info.proxy_pass = info.proxy_pass and unquote(info.proxy_pass)
        return info

    proxy_info_from_url._pipeshub_decoded = True  # type: ignore[attr-defined]
    httplib2.proxy_info_from_url = proxy_info_from_url


def _keep_socks_unavailable() -> None:
    """PySocks is installed for the managed mode. Without it, httplib2 and requests treat the standard
    proxy variables differently, and that must not change for an install that does not opt in."""
    import httplib2
    import requests.adapters

    def no_socks(*_: object, **__: object) -> None:
        raise requests.exceptions.InvalidSchema("Missing dependencies for SOCKS support.")

    httplib2.socks = None
    requests.adapters.SOCKSProxyManager = no_socks


def _log_unused_proxy(env: MutableMapping[str, str]) -> None:
    names = [n for n in _STANDARD_SPELLINGS if (env.get(n) or "").strip()]
    notes = ""
    if (env.get("PIPESHUB_NO_PROXY") or "").strip():
        notes += " PIPESHUB_NO_PROXY is not applied until then."
    if any(n.lower() == "http_proxy" for n in names) and not urllib.request.proxy_bypass_environment(_METADATA_HOSTS[0]):
        notes += f" Cloud credential lookups go to the proxy too: add {_METADATA_HOSTS[0]} to NO_PROXY."
    logger.warning(
        "%s set: not all outbound traffic uses the proxy (most connectors, sign-in, Google API clients and "
        "the Node.js services connect directly). Set PIPESHUB_HTTPS_PROXY / PIPESHUB_HTTP_PROXY to send "
        "everything through it.%s", ", ".join(names), notes,
    )


def configure_outbound() -> None:
    os.environ.update(settings(os.environ))
    if managed(os.environ):
        _keep_proxy_password_out_of_errors()
        _keep_botocore_direct()
        _decode_httplib2_proxy_credentials()
        _trust_env_by_default()
    elif any((os.environ.get(name) or "").strip() for name in _STANDARD_SPELLINGS):
        _keep_socks_unavailable()
        _log_unused_proxy(os.environ)


# What process_monitor.sh and the native launcher pass on to the services; their lists are tested against this one.
_EXPORTED = (
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "all_proxy", "no_proxy",
    "NODE_USE_ENV_PROXY", "SSL_CERT_FILE", "NODE_EXTRA_CA_CERTS", *_CA_ALIASES,
)


def main() -> None:
    # Importing the app package has already applied the settings to this process.
    env = os.environ
    if managed(env) or env.get("SSL_CERT_FILE"):
        for name in _EXPORTED:
            value = env.get(name)
            # An empty value is exported too: it clears a variable that is being ignored.
            if value is not None and "\n" not in value:
                sys.stdout.write(f"{name}={value}\n")


if __name__ == "__main__":
    main()
