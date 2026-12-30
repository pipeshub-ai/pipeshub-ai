"""What the stored code records of a project were built under: one small keep-point per project.

The keep-point is a sync point named ``gitlab-code-scheme/<project id>``. It holds the versions of the rules
that decide which folders and files get a record (the built-in path rules and the folder rule), so a later
build that reads the rules differently can tell the stored records are older than its rules and bring them
in line without asking GitLab.

    {"keepOnFullSync": true, "folderPolicy": 1, "builtinRules": 1}

* Every value is a flat scalar (int, str, bool) or JSON text in a str: Neo4j refuses a map or a list in a
  sync point (``SET sp += $data``).
* ``keepOnFullSync``: a platform full sync deletes the connector's sync points, the code checkpoint among them
  (``event_service.py``), but not this one. That is wanted: what the stored records were built under does not
  change because a full sync was asked for. A full sync's walk removes what the rules no longer keep itself.
* Written with ``update_sync_point``, which merges: a later slice adds its own fields without touching these.
  ``write_code_scheme`` accepts only scalar values and always sets ``keepOnFullSync``.
* Deleted by ``RemovedProjects._remove`` (the project is gone or deselected) through ``delete_code_scheme``.
  Nothing else deletes it; a platform full sync leaves it; turning the repository off leaves it (its version
  is still true of whatever is stored when the repository is turned back on).
* A read that raises is not "absent": ``read_code_scheme`` lets the error out so the caller waits.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.modules.parsers.code_parser.path_policy import BUILTIN_RULES_VERSION

if TYPE_CHECKING:
    from app.connectors.core.base.sync_point.sync_point import SyncPoint

# Bump when this connector keeps or drops a folder record it did not before (not the built-in path rules:
# those carry their own version, BUILTIN_RULES_VERSION). 1: folders inside skipped trees get no record.
FOLDER_POLICY_VERSION = 1

# The fields this module owns. A reader that finds them equal to the code's has nothing to bring in line.
FIELD_FOLDER_POLICY = "folderPolicy"
FIELD_BUILTIN_RULES = "builtinRules"
# The built-in rules key (``path_policy.rules_key``) the last complete walk judged paths under. Not ``builtinRules``: that one
# belongs to the folder clean-up, which only removes records. Another value walks the project once in full.
FIELD_WALKED_RULES = "walkedRules"
# A digest of the nested `.gitattributes` rules (``repos._nested_digest``) the last complete walk read through git; missing
# or "" for none. Another value walks the project once: the rules may keep, drop or re-role files no commit touches.
FIELD_WALKED_NESTED = "walkedNested"


def code_scheme_key(project_id: int | str) -> str:
    return f"gitlab-code-scheme/{project_id}"


async def read_code_scheme(sync_point: SyncPoint, project_id: int | str) -> dict[str, Any]:
    """The keep-point as stored; ``{}`` when it was never written. Raises when the read fails."""
    return await sync_point.read_sync_point(code_scheme_key(project_id)) or {}


async def write_code_scheme(sync_point: SyncPoint, project_id: int | str, **fields: object) -> None:
    """Merge ``fields`` into the keep-point (created when missing), keeping it across a platform full sync."""
    for name, value in fields.items():
        if not isinstance(value, (int, float, str, bool)):
            raise TypeError(f"code-scheme field {name!r} must be a flat scalar or JSON text, not {type(value).__name__}")
    await sync_point.update_sync_point(code_scheme_key(project_id), {**fields, "keepOnFullSync": True})


async def delete_code_scheme(sync_point: SyncPoint, project_id: int | str) -> None:
    await sync_point.delete_sync_point(code_scheme_key(project_id))


def folder_policy_current(stored: dict[str, Any]) -> bool:
    """Whether the stored folder records were built under this build's rules. Any other value (older, newer after
    a rollback, missing, not an int) is not current: this build brings the records in line with its own rules."""
    return (
        stored.get(FIELD_FOLDER_POLICY) == FOLDER_POLICY_VERSION
        and stored.get(FIELD_BUILTIN_RULES) == BUILTIN_RULES_VERSION
        and not isinstance(stored.get(FIELD_FOLDER_POLICY), bool)
    )


def current_folder_policy() -> dict[str, int]:
    return {FIELD_FOLDER_POLICY: FOLDER_POLICY_VERSION, FIELD_BUILTIN_RULES: BUILTIN_RULES_VERSION}
