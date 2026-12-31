"""Stop an Include change from emptying a repository (the guards before any prune); an Exclude that covers a repository is not stopped here.

Only the admin's filters can be blamed. ``builtin_kept`` is what the built-in rules (dependency, build output, generated,
credentials, ``.gitattributes``) keep with no admin filter; ``kept`` is what is left after Exclude and Include.

* an Include entry that selects none of ``builtin_kept`` is refused by name (a typo among good entries still wipes the
  rest of its own subtree otherwise);
* ``builtin_kept > 0`` and ``kept == 0`` with Include entries: the filters removed everything the entries were to keep; refused.
  With Exclude entries alone nothing is refused: an Exclude that covers a whole repository (``*.md`` over a docs-only repository)
  empties it, as it always did, and a refusal would also block the connector-wide full sync's unlink. An Exclude that matches every
  path (``*``, ``**/**``, ``?*``, ...: one that keeps none of a set of probe paths) is refused when it is saved (``exclude_path_problems``), since this guard no longer stops it;
* ``builtin_kept == 0``: the built-in rules alone leave nothing, which is not the admin's doing; no refusal, the prune
  runs (a repository that now holds only lock files must not fail on every run).

A walk of a truncated tree does not enter the folders the filters drop, so it never sees their files. Each such folder
the built-in rules would keep is reported (``skipped_folder``): it is evidence that the built-in rules may keep files
(so a repository whose every folder an Exclude hides is not read as empty), and an Include entry that selects it, or could
select something in it, is not reported as selecting nothing. Without that, the guard judged a different tree than a
full listing does.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.modules.parsers.code_parser.path_policy import PathPolicy

if TYPE_CHECKING:
    from collections.abc import Iterable


class FilterTally:
    def __init__(self, policy: PathPolicy) -> None:
        self._policy = policy
        self._builtin = PathPolicy(linguist=policy.linguist, generated_ok=policy.generated_ok)
        self.builtin_kept = 0
        self.kept = 0
        self.unseen = 0  # folders the built-in rules keep that the walk did not enter because the filters drop them
        self._missing = set(range(len(policy.include_specs)))  # indexes of the specs that have selected nothing yet

    @property
    def active(self) -> bool:
        return bool(self._policy.include_specs or self._policy.exclude_globs)

    def add(self, file_paths: Iterable[str]) -> None:
        for path in file_paths:
            if not self._builtin.keeps_file(path):
                continue
            self.builtin_kept += 1
            if self._policy.keeps_file(path):
                self.kept += 1
            if self._missing:
                self._missing = {i for i in self._missing if not self._policy.selects_with(i, path)}

    def skipped_folder(self, path: str) -> None:
        """A folder of a truncated walk the filters drop and so the walk did not enter: what it may hold is unknown, not absent."""
        if not self._builtin.keeps_folder(path):
            return
        self.unseen += 1
        if self._missing:
            self._missing = {i for i in self._missing if not self._policy.may_select_under(i, path)}

    def refusal(self, repo_name: str, sha: str) -> str | None:
        """The error to log and keep records for, or None when the prune may run."""
        if not self.active or (self.builtin_kept == 0 and not self.unseen):
            return None
        if self._missing:
            specs = ", ".join(repr(self._policy.include_specs[i]) for i in sorted(self._missing))
            return (
                f"Include path {specs} selects no file of {repo_name} at {sha[:10]}: check the entry. "
                "Nothing was removed and the checkpoint was not advanced."
            )
        if self.kept == 0 and self._policy.include_specs:
            return (
                f"The Exclude and Include filters leave no file of {repo_name} at {sha[:10]}. "
                "Nothing was removed and the checkpoint was not advanced."
            )
        return None
