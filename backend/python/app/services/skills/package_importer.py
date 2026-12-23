"""`SkillPackageImporter` — turns an npm package, a direct archive URL, or an
uploaded zip/tarball into a normalized, NOT-YET-PERSISTED `ImportPreview`
(name/description/content/resources/warnings).

Design (stateless preview/confirm, deliberately no server-side staging):
every `preview_*` method is a pure fetch-and-parse with no write to the
graph. The REST layer (`api/routes/skills.py`) shows the user this preview;
saving it sends the same request to the matching `/import/{npm,url,upload}/save`
route, so the server fetches and parses the source again and stores what it finds. `ImportPreview.digest`
(the content digest a run would pin) names what the user saw: a save that
finds other content is refused, so what is saved is what was previewed.
Nothing is kept between the two calls, so there is no staging to share
across query-service instances and nothing left over when the user cancels.
The older `finalize` route, fed the `content`/`resources` the preview
returned, still persists text-only skills for API clients.

Binary resource files (anything that isn't valid UTF-8 text) are refused
unless the edition's `SkillBinaryResourcePolicy` (`binary_resources.py`)
admits them; admitted ones are stored in blob storage like every other skill
file. A preview lists each refused file with its reason (`ImportPreview.refused`)
and each admitted file's warning: the save routes store nothing while files are
refused, unless the caller confirms the import without them.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import re
import unicodedata
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ValidationError

from app.agent_loop_lib.modules.providers.skills.loader import parse_skill_md
from app.agent_loop_lib.modules.providers.skills.validator import (
    MAX_RESOURCE_FILE_BYTES,
    SkillFormatError,
    SkillValidator,
    resource_bytes,
)
from app.harness.contracts.workspace import normalize_workspace_file_path
from app.services.skills.binary_resources import check_file
from app.services.skills.npm_command_parser import PackageSpec
from app.utils.error_class import error_text
from app.utils.logger import create_logger
from app.utils.public_http import (
    PublicFetchError,
    PublicFetchLimits,
    PublicFetchResponse,
    PublicUrlFetcher,
    ResponseTooLargeError,
    UnsafeUrlError,
)
from app.utils.url_redaction import redact_url
from harness_core.archive_limits import (
    EXPANDED_TOO_LARGE,
    RATIO_TOO_HIGH,
    TOO_MANY_MEMBERS,
)
from harness_core.archive_reader import (
    ENCRYPTED,
    ENTRY_TOO_LARGE,
    LINK_ENTRY,
    NOT_AN_ARCHIVE,
    SPECIAL_ENTRY,
    UNSAFE_PATH,
    ArchiveKind,
    ArchiveLimits,
    ArchiveRefused,
    iter_archive,
)
from harness_core.skills import skill_bundle_digest

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = [
    "INTERNET_IMPORT_ENV",
    "MAX_UPLOAD_BYTES",
    "ImportPreview",
    "PackageImportError",
    "SkillPackageImporter",
    "internet_import_enabled",
]

logger = create_logger(__name__)

_MIB = 1024 * 1024
# Directories/files never imported as bundled resources, on top of the
# archive-wide path guard in `_canonical_archive_path`. Not restricted to
# `scripts/`/`references/`/`assets/` — the agentskills.io spec allows "any
# additional files or directories" (real community skills rely on this,
# e.g. Anthropic's `docx` skill ships an `ooxml/` directory of scripts and
# schemas alongside a root-level `ooxml.md`), so anything under the skill
# directory is a candidate resource except these.
_IGNORED_RESOURCE_DIR_NAMES = ("__pycache__", "node_modules", ".git")
_NPM_REGISTRY_BASE = "https://registry.npmjs.org"

# GitHub repo page → downloadable archive. Codeload serves a tarball for a
# ref without an authenticated API hop; HEAD is GitHub's default-branch
# alias. Trailing `.git` / slash / `#ref` are normalized; tree/blob/archive
# paths are left alone so those can go through the Contents API instead.
_GITHUB_REPO_RE = re.compile(
    r"^https?://github\.com/(?P<owner>[A-Za-z0-9._-]+)/(?P<repo>[A-Za-z0-9._-]+?)"
    r"(?:\.git)?/?(?:#(?P<ref>[A-Za-z0-9._/-]+))?$",
)
_GITHUB_TREE_RE = re.compile(
    r"^https?://github\.com/(?P<owner>[A-Za-z0-9._-]+)/(?P<repo>[A-Za-z0-9._-]+?)"
    r"(?:\.git)?/tree/(?P<ref>[^/#]+)/(?P<subpath>.+?)/?$",
)
_GITHUB_OWNER_REPO_RE = re.compile(
    r"^https?://github\.com/(?P<owner>[A-Za-z0-9._-]+)/(?P<repo>[A-Za-z0-9._-]+)",
)
_CATALOG_INSTALL_URL = "https://www.openagentskill.com/api/skills/{slug}/install"
_MAX_MANIFEST_BYTES = 5 * _MIB
_MAX_ARCHIVE_BYTES = 50 * _MIB  # markdown and scripts, and at most a few document templates
_MAX_EXTRACTED_BYTES = 4 * _MAX_ARCHIVE_BYTES
_MAX_ARCHIVE_MEMBER_BYTES = _MAX_ARCHIVE_BYTES
# Entries of an archive as a whole: a repository's archive holds every skill in it, of which one is imported; that
# one is held to the skill limits (`SkillValidator`), and the bytes cap bounds the rest.
_MAX_ARCHIVE_MEMBERS = 5000
# Entries of a GitHub directory fetched file by file: the files of one skill at most.
_MAX_GITHUB_DIR_ENTRIES = 500
MAX_UPLOAD_BYTES = _MAX_ARCHIVE_BYTES
_MANIFEST_LIMITS = PublicFetchLimits(max_bytes=_MAX_MANIFEST_BYTES)
_ARCHIVE_LIMITS = PublicFetchLimits(max_bytes=_MAX_ARCHIVE_BYTES)
_UNSAFE_URL_MESSAGE = "This URL is not allowed: it must point to a public address."
# A GitHub directory read through the Contents API holds what an archive may: `_GitHubBudget`.
_MAX_GITHUB_DIR_DEPTH = 10
_GITHUB_FILE_LIMITS = PublicFetchLimits(max_bytes=MAX_RESOURCE_FILE_BYTES)


@dataclass
class _GitHubBudget:
    """What one GitHub directory import may still fetch, across all its subdirectories: as many entries and bytes
    as an archive may hold."""

    entries_left: int = _MAX_GITHUB_DIR_ENTRIES
    bytes_left: int = _MAX_ARCHIVE_BYTES

    def take_entry(self) -> None:
        self.entries_left -= 1
        if self.entries_left < 0:
            raise PackageImportError(f"The GitHub directory has too many files (over {_MAX_GITHUB_DIR_ENTRIES}).")

    def check_size(self, size: int) -> None:
        if size > MAX_RESOURCE_FILE_BYTES:
            raise PackageImportError(
                f"A skill file is too large (limit {MAX_RESOURCE_FILE_BYTES // _MIB} MB)."
            )
        if size > self.bytes_left:
            raise PackageImportError(
                f"The GitHub directory is too large (limit {_MAX_ARCHIVE_BYTES // _MIB} MB)."
            )

    def take_bytes(self, size: int) -> None:
        self.check_size(size)
        self.bytes_left -= size


class _NpmDist(BaseModel):
    tarball: str | None = None


class _NpmVersionManifest(BaseModel):
    """The fields we use from `GET registry.npmjs.org/<name>/<version>`."""

    version: str | None = None
    dist: _NpmDist = _NpmDist()


class PackageImportError(ValueError):
    """Raised for any fetch/extract/parse failure — always safe to show
    `str(exc)` directly to the end user (no internal details leak in)."""


@dataclass
class ImportPreview:
    name: str
    description: str
    version: str
    content: str
    # Text files as `str`; binary files the edition admits as bytes.
    resources: dict[str, str | bytes] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    # Paths of the refused files (`refused` says why).
    skipped_binary_resources: list[str] = field(default_factory=list)
    # Files that will not be imported: `{path: why}`, the reason naming the file.
    refused: dict[str, str] = field(default_factory=dict)
    # Admitted files people should know something of: `{path: warning}`.
    file_warnings: dict[str, str] = field(default_factory=dict)
    source_label: str = ""  # e.g. "npm:@acme/skill-pack@1.2.0", surfaced to the user for confirmation

    @property
    def digest(self) -> str:
        """The content digest a run would pin for this skill as found (before any rename)."""
        return skill_bundle_digest(
            {"SKILL.md": self.content.encode("utf-8"), **{p: resource_bytes(c) for p, c in self.resources.items()}}
        )


def _decode_text(data: bytes) -> str | None:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _strip_common_prefix(paths: list[str]) -> str:
    """npm tarballs always nest everything under `package/`; generic zip/tar
    archives often nest under a single `<repo-name>-<sha>/` directory. Detect
    and strip exactly one shared leading path segment, if all entries share
    one — never strips a segment that isn't common to every file, so a flat
    archive is left untouched."""
    segments = {p.split("/", 1)[0] for p in paths if "/" in p}
    if len(segments) == 1 and all(p.startswith(next(iter(segments)) + "/") for p in paths):
        return next(iter(segments)) + "/"
    return ""


def _too_large_once_extracted() -> PackageImportError:
    return PackageImportError(
        f"Archive is too large once extracted (limit {_MAX_EXTRACTED_BYTES // _MIB} MB)."
    )


def _canonical_archive_path(path: str) -> str:
    """Zip-slip guard: the one canonical, relative, NFC form of a member path, or a
    rejection (absolute, `..`/`.`/empty segments, backslashes, NUL, over-long/deep)."""
    try:
        return normalize_workspace_file_path(unicodedata.normalize("NFC", path))
    except ValueError as exc:
        raise PackageImportError(f"Archive contains an unsafe path: {path!r}") from exc


def _check_duplicate_path(path: str, seen: set[str]) -> None:
    # Resources may be materialized on a case-insensitive filesystem, so
    # case-folded aliases of one path are the same file.
    key = path.casefold()
    if key in seen:
        raise PackageImportError(f"Archive contains a duplicate path: {path!r}")
    seen.add(key)


_REFUSALS = {
    EXPANDED_TOO_LARGE: _too_large_once_extracted,
    RATIO_TOO_HIGH: _too_large_once_extracted,
    TOO_MANY_MEMBERS: lambda: PackageImportError(f"Archive has too many files (over {_MAX_ARCHIVE_MEMBERS})."),
    LINK_ENTRY: lambda: PackageImportError("Archive contains a link or special file."),
    SPECIAL_ENTRY: lambda: PackageImportError("Archive contains a link or special file."),
    ENCRYPTED: lambda: PackageImportError("Encrypted zip archives are not supported."),
    NOT_AN_ARCHIVE: lambda: PackageImportError("Not a valid zip or tar/tgz archive."),
}


def _reader_limits() -> ArchiveLimits:
    return ArchiveLimits(
        max_total_bytes=_MAX_EXTRACTED_BYTES,
        max_entry_bytes=_MAX_ARCHIVE_MEMBER_BYTES,
        max_entries=_MAX_ARCHIVE_MEMBERS,
    )


def _extract(data: bytes, kind: ArchiveKind | None) -> dict[str, bytes]:
    """Every file of the archive by canonical path, read through the shared metered reader (SEC-C-05): a member
    over a limit is refused from its header, before its bytes are inflated."""
    files: dict[str, bytes] = {}
    seen: set[str] = set()
    try:
        for entry, stream in iter_archive(io.BytesIO(data), _reader_limits(), kind=kind):
            if stream is None:
                continue
            path = _canonical_archive_path(entry.path)
            _check_duplicate_path(path, seen)
            files[path] = stream.read()
    except ArchiveRefused as exc:
        if exc.reason_code == ENTRY_TOO_LARGE:
            raise PackageImportError(f"Archive member is too large: {exc}") from exc
        if exc.reason_code == UNSAFE_PATH:
            raise PackageImportError(f"Archive contains an unsafe path ({exc}).") from exc
        refusal = _REFUSALS.get(exc.reason_code)
        if refusal is not None:
            raise refusal() from exc
        label = "zip" if kind == "zip" else "tar/tgz" if kind == "tar" else "zip or tar/tgz"
        raise PackageImportError(f"Not a valid {label} archive: {exc}") from exc
    return files


def _extract_zip(data: bytes) -> dict[str, bytes]:
    return _extract(data, "zip")


def _extract_tar(data: bytes) -> dict[str, bytes]:
    return _extract(data, "tar")


def _extract_archive(data: bytes) -> dict[str, bytes]:
    """Pick the parser from the bytes, not a name: a URL ending in .zip can redirect to a
    tarball, and an upload's name is whatever the user's machine called the file."""
    return _extract(data, None)


def _is_ignored_resource(rel_path: str) -> bool:
    """Dotfiles/dot-directories and build/VCS artifact directories are never
    imported as bundled resources — mirrors `loader._should_ignore_resource`
    for the in-repo builtin-pack path, applied here to third-party
    archives."""
    if rel_path.endswith(".pyc"):
        return True
    parts = rel_path.split("/")
    if any(part.startswith(".") for part in parts):
        return True
    return any(part in _IGNORED_RESOURCE_DIR_NAMES for part in parts[:-1])


def _skill_id_from_path(path: str) -> str:
    """Parent directory of a SKILL.md path; empty string for a root SKILL.md."""
    if path == "SKILL.md":
        return ""
    return path.rsplit("/", 2)[-2]


def _select_skill_md(paths: list[str], skill_filter: str | None) -> str:
    if not paths:
        raise PackageImportError(
            "No SKILL.md found in the archive. Skills must include a SKILL.md file "
            "at the root (see agentskills.io/specification)."
        )
    if skill_filter:
        matches = [p for p in paths if _skill_id_from_path(p) == skill_filter]
        if not matches:
            available = sorted(_skill_id_from_path(p) or "SKILL.md" for p in paths)
            raise PackageImportError(
                f"Skill {skill_filter!r} was not found in the package. "
                f"Available skills: {', '.join(available)}."
            )
        return matches[0]
    if "SKILL.md" in paths:
        return "SKILL.md"
    if len(paths) > 1:
        names = ", ".join(sorted(_skill_id_from_path(p) for p in paths))
        raise PackageImportError(
            f"This package contains multiple skills ({names}). "
            "Pass --skill <name> to choose one."
        )
    return paths[0]


def _files_to_preview(
    files: dict[str, bytes], *, source_label: str, skill_filter: str | None = None,
) -> ImportPreview:
    if not files:
        raise PackageImportError("Archive is empty.")

    prefix = _strip_common_prefix(list(files))
    stripped = {(p[len(prefix):] if prefix else p): content for p, content in files.items()}

    skill_md_paths = [p for p in stripped if p == "SKILL.md" or p.endswith("/SKILL.md")]
    skill_md_path = _select_skill_md(skill_md_paths, skill_filter)
    # A SKILL.md nested one level deeper (e.g. "my-skill/SKILL.md" inside an
    # already-stripped archive) means resource paths need that same prefix
    # stripped too, so 'scripts/foo.sh' resolves relative to SKILL.md, not the archive root.
    skill_dir_prefix = skill_md_path[: -len("SKILL.md")]

    raw_content = _decode_text(stripped[skill_md_path])
    if raw_content is None:
        raise PackageImportError("SKILL.md is not valid UTF-8 text.")

    validator = SkillValidator()
    try:
        skill = parse_skill_md(raw_content, expected_name=None, validator=validator)
    except SkillFormatError as e:
        raise PackageImportError(f"Invalid SKILL.md: {e}") from e

    resources: dict[str, str | bytes] = {}
    refused: dict[str, str] = {}
    file_warnings: dict[str, str] = {}
    for path, data in stripped.items():
        if path == skill_md_path or not path.startswith(skill_dir_prefix):
            continue
        rel = path[len(skill_dir_prefix):]
        if _is_ignored_resource(rel):
            continue
        try:
            validator.validate_resource_path(rel)
        except SkillFormatError as e:
            logger.warning("Skipping resource with an invalid path in archive: %s", error_text(e))
            # Escaped: a path refused for control or bidi characters must not reorder the text it is shown in.
            why = f"{rel}: a skill can't hold a file at this path ({e})"
            refused[rel] = why.encode("ascii", "backslashreplace").decode("ascii")
            continue
        # A file of a binary kind goes to the policy even when its bytes are UTF-8 (`check_file`).
        checked = check_file(rel, data)
        if checked.content is None:
            refused[rel] = checked.refusal
            continue
        resources[rel] = checked.content
        if checked.warning:
            file_warnings[rel] = checked.warning

    try:
        # SKILL.md counts towards the per-skill cap, as it does when the skill is created: a preview the save
        # would refuse is refused here.
        validator.validate_resource_budget(resources, skill_md=raw_content)
    except SkillFormatError as e:
        raise PackageImportError(str(e)) from e

    return ImportPreview(
        name=skill.metadata.name,
        description=skill.metadata.description,
        version=skill.metadata.version,
        content=raw_content,
        resources=resources,
        warnings=[w.message for w in validator.lint(skill)],
        skipped_binary_resources=sorted(refused),
        refused=dict(sorted(refused.items())),
        file_warnings=file_warnings,
        source_label=source_label,
    )


INTERNET_IMPORT_ENV = "SKILL_IMPORT_FROM_INTERNET"
_INTERNET_IMPORT_OFF_MESSAGE = (
    "Importing skills from npm, GitHub, the skill catalog or a URL is turned off on this server. "
    "Upload the skill as a .zip or .tar.gz instead."
)


def internet_import_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Whether a skill may be fetched from npm, GitHub, the skill catalog or a URL: ``SKILL_IMPORT_FROM_INTERNET``
    (``true`` or ``false``), else the build's default. An upload never reaches the network and is not affected."""
    raw = (os.environ if env is None else env).get(INTERNET_IMPORT_ENV, "").strip().lower()
    if raw in ("true", "1", "yes", "on"):
        return True
    if raw in ("false", "0", "no", "off"):
        return False
    if raw:
        logger.warning("%s=%r is not true or false; using the default", INTERNET_IMPORT_ENV, raw)
    from app import edition_services

    return edition_services.skill_internet_import_default()


def _require_internet_import() -> None:
    if not internet_import_enabled():
        raise PackageImportError(_INTERNET_IMPORT_OFF_MESSAGE)


class SkillPackageImporter:
    """Stateless fetch+parse for all three import sources — see module
    docstring for why there's no `confirm(staging_id)`; callers persist the
    returned `ImportPreview.content`/`.resources` directly via
    `SkillManager.create`/`write_resource`."""

    def __init__(self, fetcher: PublicUrlFetcher | None = None) -> None:
        self._fetcher = fetcher or PublicUrlFetcher()

    async def _get(self, url: str, limits: PublicFetchLimits, label: str) -> PublicFetchResponse:
        try:
            return await self._fetcher.get(url, limits)
        except UnsafeUrlError as e:
            logger.info("Blocked skill import download of %s: %s", redact_url(url), error_text(e))
            raise PackageImportError(_UNSAFE_URL_MESSAGE) from e
        except ResponseTooLargeError as e:
            raise PackageImportError(
                f"{label.capitalize()} is too large (limit {limits.max_bytes // _MIB} MB)."
            ) from e
        except PublicFetchError as e:
            logger.warning("Skill import download of %s failed: %s", redact_url(url), error_text(e))
            raise PackageImportError(f"Could not download {label}.") from e

    async def _download(
        self,
        url: str,
        limits: PublicFetchLimits,
        label: str,
        *,
        not_found_message: str | None = None,
    ) -> bytes:
        """Fetch ``url`` through the SSRF-safe fetcher. Every failure becomes a
        user-safe `PackageImportError`; internal details only reach the server log."""
        response = await self._get(url, limits, label)
        status = response.status_code
        if status == HTTPStatus.NOT_FOUND and not_found_message:
            raise PackageImportError(not_found_message)
        if not HTTPStatus.OK <= status < HTTPStatus.MULTIPLE_CHOICES:
            raise PackageImportError(f"Could not download {label} (HTTP {status}).")
        return response.content

    async def preview_npm(self, spec: PackageSpec) -> ImportPreview:
        _require_internet_import()
        raw_manifest = await self._download(
            f"{_NPM_REGISTRY_BASE}/{spec.name}/{spec.version}",
            _MANIFEST_LIMITS,
            "the npm package metadata",
            not_found_message=f"Package {spec.registry_spec!r} was not found on the npm registry.",
        )
        try:
            manifest = _NpmVersionManifest.model_validate_json(raw_manifest)
        except ValidationError as e:
            raise PackageImportError(f"The npm registry returned an invalid entry for {spec.name!r}.") from e
        tarball_url = manifest.dist.tarball
        if not tarball_url:
            raise PackageImportError(f"npm registry entry for {spec.name!r} has no downloadable tarball.")
        resolved_version = manifest.version or spec.version

        data = await self._download(tarball_url, _ARCHIVE_LIMITS, "the package tarball")
        files = await asyncio.to_thread(_extract_tar, data)
        # The edition's binary check reads every admitted file: off the event loop, as the upload preview is.
        return await asyncio.to_thread(
            _files_to_preview, files, source_label=f"npm:{spec.name}@{resolved_version}", skill_filter=spec.skill_filter,
        )

    @staticmethod
    def _codeload_url(owner: str, repo: str, ref: str = "HEAD") -> str:
        return f"https://codeload.github.com/{owner}/{repo}/tar.gz/{ref}"

    @staticmethod
    def _normalize_url(url: str) -> str:
        """Turn a GitHub repo page URL into a codeload tarball URL."""
        m = _GITHUB_REPO_RE.match(url)
        if m:
            return SkillPackageImporter._codeload_url(m["owner"], m["repo"], m.group("ref") or "HEAD")
        return url

    async def _github_contents_files(
        self, owner: str, repo: str, path: str, ref: str | None = None,
        budget: _GitHubBudget | None = None, depth: int = 0,
    ) -> dict[str, bytes] | None:
        """List a GitHub directory via the Contents API. Returns None on 403/404
        so callers can fall back to a tarball (unauthenticated Contents is
        rate-limited). ``budget`` bounds the whole tree, subdirectories included."""
        budget = budget if budget is not None else _GitHubBudget()
        if depth > _MAX_GITHUB_DIR_DEPTH:
            raise PackageImportError("The GitHub directory is nested too deeply.")
        url = f"https://api.github.com/repos/{owner}/{repo}/contents/{path}" if path else (
            f"https://api.github.com/repos/{owner}/{repo}/contents"
        )
        if ref and ref != "HEAD":
            url += f"?ref={ref}"
        response = await self._get(url, _MANIFEST_LIMITS, "the GitHub directory listing")
        if response.status_code in (HTTPStatus.FORBIDDEN, HTTPStatus.NOT_FOUND):
            return None
        if not HTTPStatus.OK <= response.status_code < HTTPStatus.MULTIPLE_CHOICES:
            raise PackageImportError(
                f"Could not download the GitHub directory listing (HTTP {response.status_code})."
            )
        try:
            payload = json.loads(response.content)
        except json.JSONDecodeError as e:
            raise PackageImportError("GitHub returned an invalid directory listing.") from e
        items: list[dict[str, Any]]
        if isinstance(payload, dict) and payload.get("type") == "file":
            items = [payload]
        elif isinstance(payload, list):
            items = [item for item in payload if isinstance(item, dict)]
        else:
            return None

        files: dict[str, bytes] = {}
        for item in items:
            item_path = item.get("path")
            if not isinstance(item_path, str):
                continue
            if item.get("type") == "file" and item.get("download_url"):
                budget.take_entry()
                declared = item.get("size")
                if isinstance(declared, int):
                    budget.check_size(declared)  # refused before it is downloaded
                data = await self._download(str(item["download_url"]), _GITHUB_FILE_LIMITS, "a skill file")
                budget.take_bytes(len(data))
                files[item_path] = data
            elif item.get("type") == "dir":
                budget.take_entry()
                nested = await self._github_contents_files(owner, repo, item_path, ref, budget, depth + 1)
                if nested:
                    files.update(nested)
        return files or None

    async def preview_url(self, url: str, skill_filter: str | None = None) -> ImportPreview:
        _require_internet_import()
        if not url.lower().startswith(("https://", "http://")):
            raise PackageImportError("Only http(s) URLs are supported.")

        tree = _GITHUB_TREE_RE.match(url)
        if tree:
            files = await self._github_contents_files(
                tree["owner"], tree["repo"], tree["subpath"].rstrip("/"), tree["ref"],
            )
            if files:
                return await asyncio.to_thread(_files_to_preview, files, source_label=f"url:{url}", skill_filter=skill_filter)
            # The listing was refused (unauthenticated requests are rate-limited): the repository's archive at that
            # ref holds the same directory; its skill is the one the path names.
            data = await self._download(
                self._codeload_url(tree["owner"], tree["repo"], tree["ref"]), _ARCHIVE_LIMITS, "the archive",
            )
            files = await asyncio.to_thread(_extract_archive, data)
            subpath = tree["subpath"].rstrip("/")
            return await asyncio.to_thread(
                _files_to_preview, files, source_label=f"url:{url}",
                skill_filter=skill_filter or subpath.rsplit("/", 1)[-1],
            )

        repo = _GITHUB_REPO_RE.match(url)
        if repo and skill_filter:
            ref = repo.group("ref")
            for subpath in (f"skills/{skill_filter}", skill_filter):
                files = await self._github_contents_files(repo["owner"], repo["repo"], subpath, ref)
                if files:
                    return await asyncio.to_thread(
                        _files_to_preview, files, source_label=f"url:{url}", skill_filter=skill_filter,
                    )

        download_url = self._normalize_url(url)
        data = await self._download(download_url, _ARCHIVE_LIMITS, "the archive")
        files = await asyncio.to_thread(_extract_archive, data)
        return await asyncio.to_thread(_files_to_preview, files, source_label=f"url:{url}", skill_filter=skill_filter)

    async def preview_catalog_slug(self, slug: str, skill_filter: str | None = None) -> ImportPreview:
        _require_internet_import()
        raw = await self._download(
            _CATALOG_INSTALL_URL.format(slug=slug),
            _MANIFEST_LIMITS,
            "the catalog entry",
            not_found_message=f"Catalog skill {slug!r} was not found.",
        )
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as e:
            raise PackageImportError(f"Catalog returned an invalid entry for {slug!r}.") from e
        repository = None
        if isinstance(payload, dict):
            urls = payload.get("urls")
            if isinstance(urls, dict):
                repository = urls.get("repository")
        if not isinstance(repository, str) or not repository:
            raise PackageImportError(f"Catalog entry for {slug!r} has no repository URL.")
        gh = _GITHUB_OWNER_REPO_RE.match(repository)
        source = (
            f"https://github.com/{gh['owner']}/{gh['repo']}" if gh else repository
        )
        return await self.preview_url(source, skill_filter=skill_filter)

    def preview_upload(self, filename: str, data: bytes) -> ImportPreview:
        """Synchronous and CPU-bound: an async caller runs it in a thread."""
        if len(data) > _MAX_ARCHIVE_BYTES:
            raise PackageImportError(f"Uploaded file is too large ({len(data)} bytes).")
        return _files_to_preview(_extract_archive(data), source_label=f"upload:{filename}")
