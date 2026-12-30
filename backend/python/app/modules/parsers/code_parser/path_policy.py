"""Which repository paths get records: one policy for every git connector.

Combines the built-in rules (``file_role``: dependency, build-output, cache,
generated and credential paths), the repo's own ``.gitattributes`` linguist
marks, and the paths a connector's admin excluded. GitHub and GitLab both ask
this, so a path gets the same answer from either (P-1, P-7, S-2).

The admin's exclude patterns are matched the way git matches them (``path_match``). A stored pattern the matcher
does not admit (saved before it existed) keeps the meaning ``glob_regex`` gave it, with a warning from the caller;
one that cannot be compiled at all is listed in ``invalid_patterns`` and the connector refuses to sync until it is
fixed, because dropping it would index what the admin excluded.
"""
from __future__ import annotations

from dataclasses import dataclass
from functools import cached_property
from typing import TYPE_CHECKING, NamedTuple

from app.modules.parsers.code_parser.file_role import (
    FileRole,
    classify_file_role,
    is_sensitive_path,
    should_index_code_file,
    should_index_code_folder,
)
from app.modules.parsers.code_parser.gitattributes import LinguistExclusions, glob_regex
from app.modules.parsers.code_parser.path_match import (
    PathMatcher,
    compile_spec,
    refusal,
    tokens_select,
    tokens_viable,
)
from app.modules.parsers.code_parser.routing import has_grammar

if TYPE_CHECKING:
    import re

__all__ = ["BUILTIN_RULES_VERSION", "EXCLUDE_MEANING_VERSION", "PathPolicy", "exclude_meaning_stale", "rules_key"]

# Bump when an Exclude Paths entry that was already saved can select different paths than it did (the matcher's rules changed). A repository
# whose last sync read the entries under an older version is walked in full once, so the records the new reading excludes are removed: an
# incremental sync only looks at the files a commit touches and would leave them searchable, frozen at their old content.
EXCLUDE_MEANING_VERSION = 2


# Bump when the built-in rules (``file_role``) keep or drop a path they did not before. A commit refused under the old rules is remembered
# with a hash of the admin's filters and this number, so it is listed again once the rules change rather than staying refused until its
# commit or the filters change.
# 2: `gen/` is judged by content, and generated files get a record when the connector indexes generated code.
BUILTIN_RULES_VERSION = 2


def exclude_meaning_stale(exclude_globs: tuple[str, ...], synced_under: object) -> bool:
    """Whether a repository last synced under another reading of its Exclude entries (one full sync is owed). Without entries nothing changed meaning."""
    return bool(exclude_globs) and synced_under != EXCLUDE_MEANING_VERSION



def rules_key(policy: PathPolicy) -> str:
    """The built-in rules a walk judged paths under: a repository whose last walk was under another key is walked once in full."""
    return f"{BUILTIN_RULES_VERSION}:g{int(policy.generated_ok)}"


class _Compiled(NamedTuple):
    matcher: PathMatcher | None
    legacy: tuple[re.Pattern[str], ...]
    invalid: tuple[tuple[str, str], ...]
    legacy_report: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class PathPolicy:
    linguist: LinguistExclusions = LinguistExclusions()
    # gitignore-style globs from the connector's "Exclude paths" filter. They
    # only ever exclude more: credential files stay excluded whatever is set.
    exclude_globs: tuple[str, ...] = ()
    # Root-anchored glob pathspecs from the connector's "Include paths" entries for THIS repository. Empty: everything
    # the other rules allow. Exclude, credential and built-in rules always win over an include.
    include_specs: tuple[str, ...] = ()
    # The connector's "Index Generated Code" switch: generated files get a record (indexed symbols-only) instead of none.
    generated_ok: bool = False

    def keeps_file(self, path: str, name: str | None = None) -> bool:
        if is_sensitive_path(path or name) or self._excluded(path, is_dir=False) or not self.included(path):
            return False
        if self.linguist.forces_in(path):
            return True
        if not (
            should_index_code_file(path, name, generated_ok=self.generated_ok)[0]
            and not self.linguist.excludes(path, generated_ok=self.generated_ok)
        ):
            return False
        # A generated file is kept only for its symbols: one with no grammar (JSON, YAML, Markdown) gets no record, as before.
        return not self.generated_ok or self.role(path, name) is not FileRole.GENERATED or has_grammar(path)

    def keeps_folder(self, path: str) -> bool:
        if self._excluded(path, is_dir=True) or not self.folder_may_hold_included(path):
            return False
        return should_index_code_folder(path, generated_ok=self.generated_ok) or self.linguist.may_force_in_under(path)

    def role(self, path: str, name: str | None = None) -> FileRole:
        """The record's role: the repo's own linguist mark first (`linguist-generated` is generated; `-linguist-generated` is
        not, whatever the path looks like), else the path rules."""
        if self.linguist.generated(path):
            return FileRole.GENERATED
        role = classify_file_role(path, name)
        if role is FileRole.GENERATED and self.linguist.unset_generated(path):
            return FileRole.SOURCE
        return role

    @cached_property
    def include_tokens(self) -> tuple:
        """This repository's include specs, each compiled once (however many there are)."""
        return tuple(compile_spec(spec) for spec in self.include_specs)

    def selects_with(self, index: int, path: str) -> bool:
        """Whether include spec number ``index`` selects the path."""
        return tokens_select(self.include_tokens[index], path)

    def may_select_under(self, index: int, folder: str) -> bool:
        """Whether include spec number ``index`` selects the folder or could select something under it."""
        tokens = self.include_tokens[index]
        return tokens_select(tokens, folder) or tokens_viable(tokens, folder)

    def included(self, path: str) -> bool:
        """Whether the include entries select this file (always true with none)."""
        return not self.include_specs or any(tokens_select(tokens, path) for tokens in self.include_tokens)

    def folder_may_hold_included(self, path: str) -> bool:
        """Whether a folder is selected by an include entry or lies on the way to one (always true with none)."""
        return not self.include_specs or any(tokens_select(t, path) or tokens_viable(t, path) for t in self.include_tokens)

    @property
    def invalid_patterns(self) -> tuple[tuple[str, str], ...]:
        """``(pattern, why)`` for every exclude pattern that cannot be compiled. A non-empty answer means: do not sync."""
        return self._compiled.invalid

    @property
    def legacy_patterns(self) -> tuple[tuple[str, str], ...]:
        """``(pattern, why)`` for patterns kept with their old (not git-exact) meaning."""
        return self._compiled.legacy_report

    def _excluded(self, path: str, *, is_dir: bool) -> bool:
        """The path, or any folder above it, matches an exclude pattern (`docs/`, `**/fixtures/**`)."""
        matcher, legacy = self._compiled.matcher, self._compiled.legacy
        if matcher is not None and matcher.matches(path, is_dir=is_dir):
            return True
        if not legacy:
            return False
        parts = path.strip("/").split("/")
        candidates = [path, f"{path.rstrip('/')}/", *("/".join(parts[:i]) + "/" for i in range(1, len(parts)))]
        return any(regex.match(c) for regex in legacy for c in candidates)

    @cached_property
    def _compiled(self) -> _Compiled:
        admitted: list[str] = []
        legacy = []
        invalid: list[tuple[str, str]] = []
        legacy_report: list[tuple[str, str]] = []
        for raw in self.exclude_globs:
            pattern = (raw or "").strip()
            if not pattern:
                continue
            why = refusal(pattern)
            if why is None:
                admitted.append(pattern)
                continue
            try:
                legacy.append(glob_regex(pattern))
            except Exception as error:
                invalid.append((pattern, f"{why}; and it does not compile ({type(error).__name__})"))
            else:
                legacy_report.append((pattern, why))
        return _Compiled(PathMatcher(admitted) if admitted else None, tuple(legacy), tuple(invalid), tuple(legacy_report))
