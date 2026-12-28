"""Directory layout of the content cache. The only place that names cache paths.

``<cache>/<org>/<connector>/`` holds, per repository: ``listing/`` (versioned listing dirs plus the
``listing.current`` pointer), ``content.git``, ``history.git`` (commits and trees, for file dates), ``staging/<uuid>/``
and an ``owner.json`` per working dir.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

    from app.connectors.core.base.content_cache.types import RepoKey

LISTING_POINTER = "listing.current"
OWNER_FILE = "owner.json"
TOMBSTONE_DIR = ".tombstones"
TRASH_DIR = ".trash"  # repositories that could not be deleted in place, moved aside until the sweeper can remove them
IDLE_AGE_FILE = ".idle-age"

_SAFE = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,127}")


def _part(value: str) -> str:
    """A path component built from an id; anything that is not a plain token is refused (never joined as given)."""
    if not _SAFE.fullmatch(value):
        raise ValueError("unsafe cache path component")
    return value


def connector_dir(cache: Path, org_id: str, connector_id: str) -> Path:
    return cache / _part(org_id) / _part(connector_id)


def idle_age_file(connector_dir: Path) -> Path:
    """Where a connector's owner writes the age after which its idle repositories are removed: the sweeper of another
    connector (they share the cache root) reads it instead of applying its own."""
    return connector_dir / IDLE_AGE_FILE


def repo_dir(cache: Path, key: RepoKey) -> Path:
    return connector_dir(cache, key.org_id, key.connector_id) / _part(key.repo_id)


def listing_dir(cache: Path, key: RepoKey) -> Path:
    """Parent of the listing versions; the pointer file lives here."""
    return repo_dir(cache, key) / "listing"


def listing_version(cache: Path, key: RepoKey, version: str) -> Path:
    return listing_dir(cache, key) / f"v.{_part(version)}"


def listing_pointer(cache: Path, key: RepoKey) -> Path:
    return listing_dir(cache, key) / LISTING_POINTER


def content_dir(cache: Path, key: RepoKey) -> Path:
    return repo_dir(cache, key) / "content.git"


def history_dir(cache: Path, key: RepoKey) -> Path:
    return repo_dir(cache, key) / "history.git"


def staging_dir(cache: Path, key: RepoKey, uuid: str) -> Path:
    return repo_dir(cache, key) / "staging" / _part(uuid)


def owner_file(directory: Path) -> Path:
    return directory / OWNER_FILE


def tombstone(cache: Path, org_id: str, connector_id: str) -> Path:
    """Beside, not inside, the connector dir, so removing the dir does not remove the mark."""
    return cache / _part(org_id) / TOMBSTONE_DIR / _part(connector_id)
