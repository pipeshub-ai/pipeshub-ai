from __future__ import annotations

import posixpath
import re
import unicodedata
from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel

from app.agent_loop_lib import composition
from app.agent_loop_lib.commands.render import is_reserved, parse_arguments
from app.agent_loop_lib.core.exceptions import AgentLoopError
from app.agent_loop_lib.modules.providers.skills.base import Skill
from harness_core.skills.types import SKILL_ENTRYPOINT, SkillBundleLimits
from harness_core.workspace.types import MAX_WORKSPACE_PATH_DEPTH

"""Deterministic, stateless spec enforcement for skills — extracted from the
original loader.py so both the loader (reading) and the store/manager
(writing) share exactly one source of truth for "is this a valid skill".

`SkillValidator` is a concrete class, not an ABC: unlike `SkillStore`/
`SkillIndex`/etc., there is no swap point here — validation rules are the
agentskills.io spec plus a couple of agent-loop-specific limits, not a
policy that should vary by backend. A future Hermes-style content/security
scanner (see the plan's "Future-Readiness" section) extends this class or
wraps it, rather than the codebase needing a second implementation today.
"""

MAX_NAME_LENGTH = 64
MAX_DESCRIPTION_LENGTH = 1024
MAX_BODY_LENGTH = 200_000  # generous cap against a runaway learning-loop write
MAX_CATEGORY_LENGTH = 64
MAX_RESOURCE_PATH_LENGTH = 255
# Per-file and per-skill caps on bundled resources (scripts/references/assets/...).
# The files live in blob storage (see graph_store.py). A run pins SKILL.md and its files
# under the harness's `SkillBundleLimits`, so the env can lower these caps but never raise
# them past it: a skill that saves is a skill a run can pin. The per-skill cap counts
# SKILL.md, as the harness does.
_BUNDLE_LIMITS = SkillBundleLimits()


def resource_limits(per_file: int, per_skill: int) -> tuple[int, int]:
    """The configured ``(per-file, per-skill)`` caps, at least 1 byte and at most the harness's."""
    return (
        min(max(1, per_file), _BUNDLE_LIMITS.max_file_bytes),
        min(max(1, per_skill), _BUNDLE_LIMITS.max_total_bytes),
    )


MAX_RESOURCE_FILE_BYTES, MAX_SKILL_RESOURCE_BYTES = resource_limits(*composition.skills_resource_limits())
# Files beside SKILL.md.
MAX_RESOURCE_FILES = _BUNDLE_LIMITS.max_files - 1
# DEL, the C1 controls, and the bidirectional overrides and isolates (a path that reads as another).
_UNSAFE_PATH_CHARS = re.compile("[\x7f-\x9f\u202a-\u202e\u2066-\u2069]")
# Marks that show nothing (zero-width space, the left-to-right / right-to-left / Arabic letter marks, the byte order
# mark): with one, a path looks like another. The joiners U+200C/U+200D are left alone, since some scripts spell
# words with them.
_INVISIBLE_PATH_CHARS = re.compile("[\u200b\u200e\u200f\u061c\ufeff]")



def resource_bytes(content: str | bytes) -> bytes:
    """A resource as stored: text is UTF-8, a binary file is its bytes."""
    return content.encode("utf-8") if isinstance(content, str) else content


_NAME_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
_CATEGORY_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")

# Soft (warning-only) thresholds from agentskills.io ecosystem guidance —
# never block a save, just surface a lint hint in the editor (see
# `SkillValidator.lint`). Kept separate from the hard MAX_* limits above,
# which the store enforces unconditionally.
BODY_LINE_WARN_THRESHOLD = 500
BODY_TOKEN_WARN_THRESHOLD = 5000  # ~4 chars/token heuristic, no tokenizer dependency here
REFERENCE_DEPTH_WARN = 1  # "one level deep from SKILL.md" per spec guidance
_WORKFLOW_SUMMARY_HINTS = (
    "first,", "then,", "step 1", "step 2", "1)", "2)", "1.", "2.",
)


class SkillLintWarning(BaseModel):
    """One non-blocking spec-conformance hint — `code` is stable/machine-
    matchable (for the frontend to render a specific icon/action), `message`
    is the human-readable text."""

    code: str
    message: str


class SkillFormatError(AgentLoopError):
    """SKILL.md content (or an agent-loop extension field) violates spec."""


class SkillValidator:
    """Deterministic validation — no I/O, no LLM calls, no state."""

    def validate_name(self, name: object) -> None:
        if not isinstance(name, str) or not name:
            raise SkillFormatError("SKILL.md frontmatter requires a non-empty 'name'")
        if len(name) > MAX_NAME_LENGTH:
            raise SkillFormatError(f"Skill name {name!r} exceeds the {MAX_NAME_LENGTH}-character limit")
        if not _NAME_RE.fullmatch(name):
            raise SkillFormatError(
                f"Skill name {name!r} must be lowercase alphanumeric with single hyphens "
                "only (no leading/trailing/consecutive hyphens)"
            )

    def validate_description(self, description: object) -> None:
        if not isinstance(description, str) or not description:
            raise SkillFormatError("SKILL.md frontmatter requires a non-empty 'description'")
        if len(description) > MAX_DESCRIPTION_LENGTH:
            raise SkillFormatError(
                f"Skill description exceeds the {MAX_DESCRIPTION_LENGTH}-character limit "
                f"({len(description)})"
            )

    def validate_category(self, category: str | None) -> None:
        if category is None:
            return
        if len(category) > MAX_CATEGORY_LENGTH or not _CATEGORY_RE.fullmatch(category):
            raise SkillFormatError(
                f"Category {category!r} must be lowercase alphanumeric with single hyphens only "
                f"(max {MAX_CATEGORY_LENGTH} chars)"
            )

    def validate_body(self, body: object) -> None:
        if not isinstance(body, str) or not body.strip():
            raise SkillFormatError("SKILL.md body must be non-empty")
        if len(body) > MAX_BODY_LENGTH:
            raise SkillFormatError(f"SKILL.md body exceeds the {MAX_BODY_LENGTH}-character limit")

    def validate_resource_path(self, path: object) -> None:
        """Guards every bundled-resource write path (graph store, filesystem
        store, the package importer's collection loop, the REST `resource`
        route, and `skill_manage`'s `write_file`/`remove_file` actions) —
        the single source of truth so a traversal/absolute path can never
        reach `_upload_staged_files` at sandbox-upload time, where it would
        raise mid-run and abort every later `run_code` call in that agent
        turn instead of failing fast at write time."""
        if not isinstance(path, str) or not path:
            raise SkillFormatError("Resource path must be a non-empty string")
        if len(path) > MAX_RESOURCE_PATH_LENGTH:
            raise SkillFormatError(
                f"Resource path {path!r} exceeds the {MAX_RESOURCE_PATH_LENGTH}-character limit"
            )
        if any(ord(ch) < 0x20 for ch in path) or _UNSAFE_PATH_CHARS.search(path):
            raise SkillFormatError(f"Resource path {path!r} contains control characters")
        if "<" in path or ">" in path:
            # The API gateway refuses such a path on reads and deletes, so a file stored under it could not be reached.
            raise SkillFormatError(f"Resource path {path!r} must not contain '<' or '>'")
        if _INVISIBLE_PATH_CHARS.search(path):
            raise SkillFormatError(f"Resource path {path!r} contains invisible characters")
        if unicodedata.normalize("NFC", path) != path:
            # The harness keys a pinned file by its NFC form: another form would be a second name for it.
            raise SkillFormatError(f"Resource path {path!r} must be in Unicode NFC form")
        if "\\" in path:
            raise SkillFormatError(f"Resource path {path!r} must use forward slashes, not backslashes")
        if path.startswith("/"):
            raise SkillFormatError(f"Resource path {path!r} must be relative, not absolute")
        normalized = posixpath.normpath(path)
        if ".." in path.split("/"):
            raise SkillFormatError(f"Resource path {path!r} must not contain '..' traversal segments")
        if normalized != path or normalized == ".":
            raise SkillFormatError(
                f"Resource path {path!r} must be a plain file path: no '.' segments, empty segments or trailing '/'"
            )
        # SKILL.md is a file beside every resource, so nothing may sit under that name either.
        if normalized.split("/", 1)[0].casefold() == SKILL_ENTRYPOINT.casefold():
            raise SkillFormatError(
                "Resource path must not be 'SKILL.md' — that name is reserved for the "
                "skill's own instructions file"
            )
        if normalized.count("/") + 1 > MAX_WORKSPACE_PATH_DEPTH:
            raise SkillFormatError(f"Resource path {path!r} is nested deeper than {MAX_WORKSPACE_PATH_DEPTH} levels")

    def validate_resource_budget(
        self, resources: Mapping[str, str | bytes], *, skill_md: str | None = None,
    ) -> None:
        """Per-file and per-skill byte caps on bundled resources — called
        after `validate_resource_path` on every write path that persists a
        full `{path: content}` map (create/update with `resources=`, the
        importer's preview, and each store's `write_resource` post-merge
        check). ``skill_md``, the SKILL.md text written beside them, counts
        towards the per-skill cap."""
        self.validate_resource_sizes(
            {path: len(resource_bytes(c)) for path, c in resources.items()},
            skill_md_bytes=len(skill_md.encode("utf-8")) if skill_md is not None else 0,
        )

    def validate_resource_sizes(self, sizes: Mapping[str, int], *, skill_md_bytes: int = 0) -> None:
        """`validate_resource_budget` over sizes already known (a store that keeps only metadata), all of a
        skill's paths at once: also the file count, and no two paths that are one file to the harness (the same
        after NFC normalisation and case folding; it would refuse the bundle)."""
        if len(sizes) > MAX_RESOURCE_FILES:
            raise SkillFormatError(
                f"A skill bundles at most {MAX_RESOURCE_FILES} resource files ({len(sizes)})"
            )
        seen: dict[str, str] = {}
        for path in sizes:
            alias = unicodedata.normalize("NFC", path).casefold()
            if alias in seen:
                raise SkillFormatError(f"Resource paths {seen[alias]!r} and {path!r} differ only by case or form")
            seen[alias] = path
        # A file and a folder of the same name can't both be written to a sandbox.
        for alias, path in seen.items():
            parts = alias.split("/")
            for depth in range(1, len(parts)):
                folder = seen.get("/".join(parts[:depth]))
                if folder is not None:
                    raise SkillFormatError(f"Resource {folder!r} is a file, so {path!r} can't be inside it")
        if skill_md_bytes > MAX_RESOURCE_FILE_BYTES:
            raise SkillFormatError(
                f"SKILL.md is {skill_md_bytes} bytes, exceeding the {MAX_RESOURCE_FILE_BYTES}-byte per-file limit"
            )
        total = skill_md_bytes
        for path, size in sizes.items():
            if size > MAX_RESOURCE_FILE_BYTES:
                raise SkillFormatError(
                    f"Resource {path!r} is {size} bytes, exceeding the "
                    f"{MAX_RESOURCE_FILE_BYTES}-byte per-file limit"
                )
            total += size
        if total > MAX_SKILL_RESOURCE_BYTES:
            raise SkillFormatError(
                f"Bundled resources and SKILL.md total {total} bytes, exceeding the "
                f"{MAX_SKILL_RESOURCE_BYTES}-byte per-skill limit"
            )

    def validate_frontmatter(self, data: dict[str, Any]) -> None:
        """Structural validation of a raw parsed-YAML frontmatter dict —
        called by the loader right after `yaml.safe_load`, before a `Skill`
        is even constructed."""
        self.validate_name(data.get("name"))
        self.validate_description(data.get("description"))
        self.validate_command(data)

    def validate_command(self, data: dict[str, Any]) -> None:
        """The /command fields (SLASH1): well-formed arguments, and no engine word as a command name."""
        from app.agent_loop_lib.modules.providers.skills.base import (
            AGENT_LOOP_NAMESPACE,
        )

        metadata = data.get("metadata")
        ext = metadata.get(AGENT_LOOP_NAMESPACE) if isinstance(metadata, dict) else None
        if not isinstance(ext, dict):
            return
        invocation = ext.get("invocation")
        if invocation is not None and not isinstance(invocation, dict):
            raise SkillFormatError("'invocation' must be a mapping with 'user' and 'model'")
        try:
            parse_arguments(ext.get("arguments"))
        except ValueError as e:
            raise SkillFormatError(f"Invalid command arguments: {e}") from e
        if isinstance(invocation, dict) and invocation.get("user") is True and is_reserved(str(data.get("name"))):
            raise SkillFormatError(f"{data.get('name')!r} is an engine command name and cannot be a /command")

    def validate_skill(self, skill: Skill, *, expected_name: str | None = None) -> None:
        """Full validation of an assembled `Skill` — called by the store
        before any create/update touches disk."""
        self.validate_name(skill.metadata.name)
        self.validate_description(skill.metadata.description)
        self.validate_body(skill.body)
        self.validate_category(skill.metadata.category)
        self.validate_category(skill.metadata.subcategory)
        if expected_name is not None and skill.metadata.name != expected_name:
            raise SkillFormatError(
                f"Skill 'name' ({skill.metadata.name!r}) must match its directory name "
                f"({expected_name!r})"
            )

    def lint(self, skill: Skill) -> list[SkillLintWarning]:
        """Non-blocking agentskills.io conformance hints — called by the
        `/skills/validate` route (and, before that, by the editor's save
        pipeline) IN ADDITION TO `validate_skill`, never instead of it: a
        warning never prevents a save, but `validate_skill`'s
        `SkillFormatError` always does. Deterministic and cheap (no I/O,
        no LLM) by the same design constraint as the rest of this class."""
        warnings: list[SkillLintWarning] = []
        body = skill.body

        line_count = body.count("\n") + 1
        if line_count > BODY_LINE_WARN_THRESHOLD:
            warnings.append(SkillLintWarning(
                code="body_too_long",
                message=(
                    f"Body is {line_count} lines — agentskills.io guidance recommends staying "
                    f"under {BODY_LINE_WARN_THRESHOLD} lines; move detail into a bundled "
                    "reference file instead."
                ),
            ))
        approx_tokens = len(body) // 4
        if approx_tokens > BODY_TOKEN_WARN_THRESHOLD:
            warnings.append(SkillLintWarning(
                code="body_token_estimate_high",
                message=(
                    f"Body is roughly {approx_tokens} tokens (~{BODY_TOKEN_WARN_THRESHOLD}+ is "
                    "the guidance ceiling) — consider splitting into resources loaded on demand."
                ),
            ))

        description_lower = skill.metadata.description.lower()
        if any(hint in description_lower for hint in _WORKFLOW_SUMMARY_HINTS):
            warnings.append(SkillLintWarning(
                code="description_summarizes_workflow",
                message=(
                    "Description reads like a step-by-step summary. Per Anthropic's testing, "
                    "models follow the description instead of reading the body — describe WHAT "
                    "the skill does and WHEN to use it, not HOW."
                ),
            ))

        for path in (*skill.resources.get("scripts", []), *skill.resources.get("references", []),
                     *skill.resources.get("assets", [])):
            if path.count("/") > REFERENCE_DEPTH_WARN:
                warnings.append(SkillLintWarning(
                    code="reference_nested_too_deep",
                    message=f"Resource {path!r} is nested more than one level deep from SKILL.md.",
                ))
                break

        return warnings
