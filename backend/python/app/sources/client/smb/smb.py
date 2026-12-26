"""Instance-scoped SMB 2/3 client. Never uses the process-global session cache."""

from __future__ import annotations

import asyncio
import errno
import ipaddress
import stat
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, BinaryIO, TypeVar

from app.connectors.core.constants import ConfigPaths
from app.connectors.sources.network_share.entry import DirectoryEntry, ShareInfo
from app.connectors.sources.network_share.errors import (
    AccessDeniedError,
    DirectoryListingError,
    NetworkShareAuthError,
    ShareListingError,
)
from app.sources.client.iclient import IClient
from app.sources.client.smb.errors import describe, is_sign_in_refusal, nt_status
from app.sources.client.smb.share_enum import enumerate_shares
from app.utils.url_fetcher import (
    HostCheckError,
    announce_refused,
    check_addresses,
    literal_ip,
    public_address_refusal,
    resolved_addresses,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from logging import Logger
    from types import ModuleType

    from app.config.configuration_service import ConfigurationService

REPARSE_POINT = 0x0400
STATUS_ACCESS_DENIED = 0xC0000022
# smbclient waits 60 s by default, longer than a gateway holds a request open.
CONNECTION_TIMEOUT_SECONDS = 15
LOOKUP_TIMEOUT_SECONDS = 5
# getaddrinfo has no timeout. A lookup left running here does not hold a client's lock.
_lookups = ThreadPoolExecutor(max_workers=4, thread_name_prefix="smb-lookup")
_T = TypeVar("_T")


class _Active(threading.local):
    # The address rules of the clients whose lock this thread holds, innermost last.
    public_only: list[bool]

    def __init__(self) -> None:
        self.public_only = []


_active = _Active()


class _ClientLock:
    """The client's re-entrant lock. While held, sessions smbclient opens on this thread
    (DFS referrals go through the global pool) follow the client's address rule."""

    def __init__(self, *, public_only: bool) -> None:
        self._lock = threading.RLock()
        self._public_only = public_only

    def __enter__(self) -> None:
        self._lock.acquire()
        _active.public_only.append(self._public_only)

    def __exit__(self, *exc: object) -> None:
        _active.public_only.pop()
        self._lock.release()


def _as_datetime(value: object) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    return None


def _stat_time(result: object, field: str) -> datetime | None:
    """A stat time equal to the one a directory listing gives for the same file.

    ``st_mtime`` is float seconds and rounds to a neighbouring microsecond for
    about half of all files, which changes the revision of an unchanged file.
    """
    nanos = getattr(result, f"{field}_ns", None)
    if isinstance(nanos, int):
        return datetime.fromtimestamp(0, tz=timezone.utc) + timedelta(microseconds=nanos // 1000)
    return _as_datetime(getattr(result, field, None))


def dial_address(server: str, *, public_only: bool = False) -> str:
    """The address to connect to for ``server``, looked up once.

    Every path is then built on this address, so a second lookup cannot move the
    connection. The deployment's rule for hosts users type applies (``check_addresses``:
    link-local and cloud metadata never, private ones not while
    PIPESHUB_BLOCK_PRIVATE_ADDRESSES is on), and loopback, unspecified and multicast
    addresses are never a file server either. Sessions authenticate with NTLM (the image
    has no Kerberos), which does not need the server's name.

    ``public_only`` (personal connectors) allows public addresses only, whatever the
    deployment setting, and refuses with one message whatever the reason.

    Raises:
        NetworkShareAuthError: the name doesn't resolve or an address is refused.
    """
    literal = literal_ip(server)
    refusal = public_address_refusal(server) if public_only else None
    try:
        addresses = (
            [literal]
            if literal is not None
            else _lookups.submit(resolved_addresses, server).result(timeout=LOOKUP_TIMEOUT_SECONDS)
        )
    except TimeoutError as exc:
        raise NetworkShareAuthError(refusal or f'Looking up "{server}" timed out. Check the server name.') from exc
    if not addresses:
        raise NetworkShareAuthError(refusal or f'Could not find a server named "{server}". Check the server name.')
    plain = [
        a.ipv4_mapped if isinstance(a, ipaddress.IPv6Address) and a.ipv4_mapped is not None else a
        for a in addresses
    ]
    refused = next((a for a in plain if a.is_loopback or a.is_unspecified or a.is_multicast), None)
    if refused is not None:
        announce_refused(refused)
        raise NetworkShareAuthError(refusal or (
            f"The SMB server address {server} is not allowed: loopback, link-local and multicast "
            "addresses cannot be used."
        ))
    try:
        check_addresses(server, addresses, public_only=public_only)
    except HostCheckError as exc:
        raise NetworkShareAuthError(str(exc)) from exc
    return str(next((a for a in plain if a.version == 4), plain[0]))


def _vet_every_session(pool: ModuleType) -> None:
    """Send every session smbclient opens through ``dial_address``.

    A DFS referral makes smbclient open a session to a server the user never typed
    (``get_smb_tree`` and ``_resolve_dfs`` call ``_pool.register_session``).
    smbprotocol is pinned, so the private name is stable.
    """
    original = pool.register_session
    if getattr(original, "vetted", False) is True:
        return

    def register_session(server: str, *args: object, **kwargs: object) -> object:
        # No client holding its lock on this thread: the strict rule, not the deployment default.
        public_only = _active.public_only[-1] if _active.public_only else True
        return original(dial_address(server, public_only=public_only), *args, **kwargs)

    register_session.vetted = True  # type: ignore[attr-defined]
    pool.register_session = register_session


def unc(server: str, share: str, rel: str = "") -> str:
    rel = rel.replace("/", "\\").strip("\\")
    if rel:
        return rf"\\{server}\{share}\{rel}"
    return rf"\\{server}\{share}"


class SmbClient(IClient):
    def __init__(
        self,
        *,
        server: str,
        username: str,
        password: str,
        port: int = 445,
        domain: str = "",
        share: str | None = None,
        logger: Logger | None = None,
        public_only: bool = False,
    ) -> None:
        # smbclient takes an IPv6 address without the brackets a URL would use.
        self.server = server.removeprefix("[").removesuffix("]")
        # The address actually dialled, set when the session is registered.
        self.host = self.server
        self.port = port
        self.username = f"{domain}\\{username}" if domain else username
        self.password = password
        self.default_share = share
        self.logger = logger
        self._connection_cache: dict[str, Any] = {}
        self._registered = False
        # smbprotocol does not wait for SMB credits. Requests from several
        # threads on one connection fail with "requires 1 credits but only 0
        # credits are available" and can leave the connection at zero for good.
        self._io_lock = _ClientLock(public_only=public_only)
        self.public_only = public_only

    def get_client(self) -> dict[str, Any]:
        return self._connection_cache

    def connection_cache(self) -> dict[str, Any]:
        return self._connection_cache

    def _smbclient(self) -> object:
        try:
            import smbclient
            from smbclient import _pool
        except ImportError as exc:
            raise NetworkShareAuthError(
                "smbprotocol is not installed. Add smbprotocol to the Python environment."
            ) from exc
        _vet_every_session(_pool)
        return smbclient

    def serialized(self, fn: Callable[..., _T], *args: object) -> _T:
        """Run one call on this connection at a time. Handles from open_file go through here too."""
        with self._io_lock:
            return fn(*args)

    def register(self) -> None:
        with self._io_lock:
            if self._registered:
                return
            self.host = dial_address(self.server, public_only=self.public_only)
            smbclient = self._smbclient()
            try:
                smbclient.register_session(
                    self.host,
                    username=self.username,
                    password=self.password,
                    port=self.port,
                    connection_timeout=CONNECTION_TIMEOUT_SECONDS,
                    connection_cache=self._connection_cache,
                )
            except Exception as exc:
                if is_sign_in_refusal(exc):
                    raise NetworkShareAuthError(self._describe(exc)) from exc
                raise
            self._registered = True

    def _describe(self, exc: BaseException) -> str:
        return describe(exc, server=self.server, share=self.default_share, port=self.port)

    def close(self) -> None:
        with self._io_lock:
            smbclient = self._smbclient()
            smbclient.reset_connection_cache(connection_cache=self._connection_cache)
            self._connection_cache.clear()
            self._registered = False

    def _kwargs(self) -> dict[str, Any]:
        # smbprotocol keeps credentials only inside the live session. After the
        # server drops the connection it opens a new one from these arguments.
        return {
            "connection_cache": self._connection_cache,
            "port": self.port,
            "username": self.username,
            "password": self.password,
            "connection_timeout": CONNECTION_TIMEOUT_SECONDS,
        }

    def list_directory(self, share: str, path: str) -> list[DirectoryEntry]:
        with self._io_lock:
            return self._list_directory(share, path)

    def _list_directory(self, share: str, path: str) -> list[DirectoryEntry]:
        self.register()
        smbclient = self._smbclient()
        target = unc(self.host, share, path)
        entries: list[DirectoryEntry] = []
        try:
            with smbclient.scandir(target, **self._kwargs()) as scan:
                entries.extend(self._from_dir_entry(item) for item in scan)
        except FileNotFoundError:
            raise
        except Exception as exc:
            # smbclient raises SMBOSError (ntstatus), smbprotocol SMBResponseException (status). The
            # message reads "Unknown NtStatus error returned 'STATUS_ACCESS_DENIED'", not "access denied".
            # A refused sign-in also arrives here when smbclient reconnects a dropped session.
            if is_sign_in_refusal(exc):
                raise NetworkShareAuthError(self._describe(exc)) from exc
            if STATUS_ACCESS_DENIED in (getattr(exc, "ntstatus", None), getattr(exc, "status", None)):
                raise AccessDeniedError(share, path, str(exc)) from exc
            message = str(exc).lower()
            if "not found" in message or "no such" in message:
                raise FileNotFoundError(target) from exc
            # The walk stops on an auth error, so only a logon failure may become one; "access
            # denied" or "unsuccessful" here is this folder's own failure. An error with an NT
            # status was judged above, and its text names the path, which may contain "logon".
            if nt_status(exc) is None and "logon" in message:
                raise NetworkShareAuthError(str(exc)) from exc
            raise DirectoryListingError(share, path, str(exc)) from exc
        return entries

    def stat(self, share: str, path: str, *, follow: bool = True) -> DirectoryEntry | None:
        with self._io_lock:
            return self._stat(share, path, follow=follow)

    def _stat(self, share: str, path: str, *, follow: bool = True) -> DirectoryEntry | None:
        self.register()
        smbclient = self._smbclient()
        target = unc(self.host, share, path)
        try:
            result = smbclient.stat(target, follow_symlinks=follow, **self._kwargs())
        except FileNotFoundError:
            return None
        except Exception as exc:
            if is_sign_in_refusal(exc):
                raise NetworkShareAuthError(self._describe(exc)) from exc
            if nt_status(exc) == STATUS_ACCESS_DENIED:
                raise AccessDeniedError(share, path, str(exc)) from exc
            message = str(exc).lower()
            if "not found" in message or "no such" in message:
                return None
            raise DirectoryListingError(share, path, str(exc)) from exc
        name = path.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1] if path else share
        is_dir = stat.S_ISDIR(result.st_mode)
        attrs = int(getattr(result, "st_file_attributes", 0) or 0)
        return DirectoryEntry(
            name=name,
            is_directory=is_dir,
            is_symlink=stat.S_ISLNK(result.st_mode),
            is_reparse=bool(attrs & REPARSE_POINT),
            size=int(result.st_size or 0),
            created_time=_stat_time(result, "st_ctime"),
            last_write_time=_stat_time(result, "st_mtime"),
            file_id=int(result.st_ino) if getattr(result, "st_ino", None) else None,
            attributes=attrs,
        )

    def open_file(self, share: str, path: str) -> BinaryIO:
        with self._io_lock:
            self.register()
            smbclient = self._smbclient()
            target = unc(self.host, share, path)
            try:
                # The default share mode for "rb" is read-only, so two overlapping
                # previews of one file fail with STATUS_SHARING_VIOLATION.
                return smbclient.open_file(
                    target, mode="rb", buffering=0, share_access="rwd", **self._kwargs()
                )
            except Exception as exc:
                # Listing a folder takes less than reading its files, so a file the walk found
                # may still be refused here. smbclient also reconnects a dropped session here.
                if is_sign_in_refusal(exc):
                    raise NetworkShareAuthError(self._describe(exc)) from exc
                if nt_status(exc) == STATUS_ACCESS_DENIED:
                    raise AccessDeniedError(share, path, str(exc)) from exc
                # errno, not the message: the message names the file.
                if getattr(exc, "errno", None) == errno.ENOENT:
                    raise FileNotFoundError(target) from exc
                raise

    def list_shares(self) -> list[ShareInfo]:
        with self._io_lock:
            self.register()
            try:
                return enumerate_shares(self.host, self._connection_cache, port=self.port)
            except ShareListingError:
                if self.default_share:
                    return [ShareInfo(name=self.default_share, share_type="disk")]
                raise

    def _from_dir_entry(self, item: object) -> DirectoryEntry:
        info = getattr(item, "smb_info", None)
        name = getattr(item, "name", "") or ""
        is_dir = bool(item.is_dir()) if callable(getattr(item, "is_dir", None)) else False
        is_link = bool(item.is_symlink()) if callable(getattr(item, "is_symlink", None)) else False
        inode = item.inode() if callable(getattr(item, "inode", None)) else None
        size = int(getattr(info, "end_of_file", 0) or 0) if info is not None else 0
        created = _as_datetime(getattr(info, "creation_time", None) if info is not None else None)
        written = _as_datetime(getattr(info, "last_write_time", None) if info is not None else None)
        attrs = int(getattr(info, "file_attributes", 0) or 0) if info is not None else 0
        file_id = int(inode) if inode else None
        return DirectoryEntry(
            name=name,
            is_directory=is_dir,
            is_symlink=is_link,
            is_reparse=bool(attrs & REPARSE_POINT),
            size=size,
            created_time=created,
            last_write_time=written,
            file_id=file_id,
            attributes=attrs,
        )

    @classmethod
    async def build_from_services(
        cls,
        logger: Logger,
        config_service: ConfigurationService,
        connector_instance_id: str,
        *,
        public_only: bool = False,
    ) -> "SmbClient":
        config = await config_service.get_config(
            ConfigPaths.CONNECTOR_CONFIG_PATH.format(connector_id=connector_instance_id)
        )
        if not config:
            raise NetworkShareAuthError("SMB configuration not found")
        auth = config.get("auth") or {}
        server = (auth.get("server") or "").strip()
        username = (auth.get("username") or "").strip()
        password = auth.get("password")
        if not server or not username or not password:
            raise NetworkShareAuthError("SMB server, username, and password are required")
        port = int(auth.get("port") or 445)
        domain = (auth.get("domain") or "").strip()
        share = (auth.get("share") or "").strip() or None
        client = cls(
            server=server,
            username=username,
            password=password,
            port=port,
            domain=domain,
            share=share,
            logger=logger,
            public_only=public_only,
        )
        await asyncio.to_thread(client.register)
        return client
