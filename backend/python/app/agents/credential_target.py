"""Which target a stored credential was obtained for, checked whenever the credential would be sent.

A credential is stamped with a fingerprint of its target (the normalised server URL, plus the OAuth issuer and client for
OAuth). At use time a credential whose fingerprint is not the instance's current one is treated as absent, whatever
order an edit's save and purge ran in or whether the purge ran at all. A credential stored before the stamp existed is
adopted by the current target only when the target has not changed since that credential was last updated.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Optional
from urllib.parse import urlsplit

import httpx

from app.config.configuration_service import NO_CHANGE, ConfigurationService

FINGERPRINT_FIELD = "targetFingerprint"


def _host(url: str, hostname: Optional[str]) -> str:
    """The host httpx sends for ``url`` (IDNA 2008 / UTS 46, so ``faß.de`` is not ``fass.de``), lower case, no trailing dot,
    an IPv6 literal in brackets. A URL httpx refuses keeps the parsed host as it is."""
    try:
        host = httpx.URL(url).raw_host.decode("ascii")
    except (httpx.InvalidURL, UnicodeError, TypeError):
        host = hostname or ""
    host = host.lower().rstrip(".")
    return f"[{host}]" if ":" in host else host


def _path(path: str) -> str:
    """Dot segments resolved and repeated slashes collapsed; no trailing slash."""
    out: list[str] = []
    for segment in path.split("/"):
        if segment in ("", "."):
            continue
        if segment == "..":
            if out:
                out.pop()
            continue
        out.append(segment)
    return "/" + "/".join(out) if out else ""


def normalise_url(url: Optional[str], *, origin_only: bool = False) -> str:
    """The same target spelled differently gives the same text; two different targets never do. Empty for no URL."""
    if not url:
        return ""
    parts = urlsplit(url.strip())
    scheme, host = parts.scheme.lower(), _host(url.strip(), parts.hostname)
    port = parts.port
    if port is not None and port == {"http": 80, "https": 443}.get(scheme):
        port = None
    netloc = f"{host}:{port}" if port is not None else host
    if origin_only:
        return f"{scheme}://{netloc}"
    return f"{scheme}://{netloc}{_path(parts.path)}" + (
        f"?{parts.query}" if parts.query else ""
    )


def fingerprint(*parts: object) -> str:
    return hashlib.sha256(
        json.dumps(parts, sort_keys=True, default=str, separators=(",", ":")).encode()
    ).hexdigest()


def judge(
    stored: Optional[str],
    current: str,
    *,
    target_changed_at: Optional[int],
    credential_obtained_at: Optional[int],
) -> str:
    """``"match"`` (send it), ``"adopt"`` (a legacy credential the unchanged target may claim) or ``"refuse"``."""
    if stored is not None:
        return "match" if stored == current else "refuse"
    if target_changed_at is None:
        return "adopt"
    # ``credential_obtained_at`` is when the credential was obtained, never when it was last written (a refresh writes it).
    return (
        "adopt"
        if credential_obtained_at is not None
        and target_changed_at <= credential_obtained_at
        else "refuse"
    )


async def stamp_if_unstamped(
    config_service: ConfigurationService, path: str, current_fingerprint: str
) -> None:
    """Record the target on a legacy credential once it was adopted; never overwrites a stamp."""

    def stamp(current: Any) -> Any:  # noqa: ANN401
        if not isinstance(current, dict) or current.get(FINGERPRINT_FIELD) is not None:
            return NO_CHANGE
        return {**current, FINGERPRINT_FIELD: current_fingerprint}

    try:
        await config_service.update_config(path, stamp)
    except Exception:  # the adoption holds for this use; the next use tries again
        return


async def purge_if_refused(
    config_service: ConfigurationService, path: str, current_fingerprint: str
) -> None:
    """Lazy cleanup of a refused credential. Skipped when a credential for the current target landed meanwhile."""
    try:
        latest = await config_service.get_config(path, default=None, use_cache=False)
        if (
            isinstance(latest, dict)
            and latest.get(FINGERPRINT_FIELD) != current_fingerprint
        ):
            await config_service.delete_config(path)
    except Exception:  # cleanup only; the credential is already never sent
        return
