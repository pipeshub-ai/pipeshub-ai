"""Where a cut-short full sync of a project's code stands, kept so the next run continues instead of starting over.

The stored point lives in the project's keep-point (``gitlab-code-scheme/<project id>``, see ``code_scheme``), next to the
rules version, because a platform full sync deletes the code checkpoint (and so any cursor kept in it) but not the keep-point:

    {"walkV": 1, "walkSha": "<commit the walk runs at>", "walkSource": "api" | "git", "walkPage": <pages done>,
     "walkCursor": "<GraphQL end cursor>", "walkVirgin": <nothing was stored when the walk began>,
     "walkPolicy": "<fingerprint of the path rules>", "walkPath": "<project path>", "walkBranch": "<branch>",
     "walkMovingTo": "<commit the walked part is being brought to, or empty>"}

Every value is a flat scalar (Neo4j refuses a map or a list in a sync point). ``walkSha == ""`` means no walk is open.

What a continued walk may and may not do:

* It continues at the walk's **own** commit, even when the branch head has moved on (the caller then diffs from that
  commit to the head). The cursor of a GraphQL walk is only valid for the commit it was taken at.
* A git listing is of the head, so a git walk whose head moved first brings the part it already walked (the paths up to
  ``walkCursor``, the key of the last entry written: its path, with a ``/`` after a folder, in git's own tree order) from the
  commit it ran at to the new head, as any change is applied; then it moves its commit to the new head and goes on with the
  entries after the cursor, every write at the new head. It is finished at the head, so no catch-up from its first commit
  is needed, and a walk longer than one run still ends on a branch that moves between runs.
* It never trusts state taken under other rules (path, branch, Include and Exclude entries, ``.gitattributes``, built-in rules) or from
  the other listing source (a GraphQL cursor means nothing to a git listing and the other way round): that restarts.
* A walk that began with nothing stored (``walkVirgin``) cannot have stale records, so a continued API walk may skip the
  prune it could not do (it did not see the pages an earlier run wrote). A git listing is local, so a continued git walk
  reads the pages it skips (no write) and still prunes exactly.
* A walk GitLab no longer has (``not our ref``, an empty answer for the saved cursor) restarts from the first page.
"""

from __future__ import annotations

import hashlib
import math
import os
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from .code_scheme import read_code_scheme, write_code_scheme

if TYPE_CHECKING:
    from app.connectors.core.base.sync_point.sync_point import SyncPoint

# 2: the policy fingerprint says whether the .gitattributes rules were read; a walk saved before cannot tell, so it restarts.
WALK_VERSION: Final = 2
SOURCE_API: Final = "api"
SOURCE_GIT: Final = "git"

PAGES_PER_RUN_ENV: Final = "GITLAB_WALK_PAGES_PER_RUN"
BUDGET_ENV: Final = "GITLAB_CODE_BUDGET_SECONDS"
SAVE_EVERY_ENV: Final = "GITLAB_WALK_SAVE_PAGES"

# A GraphQL page is 100 entries. A run's share of the account's request window is about 250 calls (5 minutes of the
# 100-per-minute window split with the rest of the connector), so a walk that cannot finish in a run stops there.
DEFAULT_API_PAGES_PER_RUN: Final = 250
# The time one project's code step may take in a run before the others get their turn (0 turns it off).
DEFAULT_BUDGET_S: Final = 1800.0
# Pages between two saves of the position (a save is one small sync point write).
DEFAULT_SAVE_EVERY_PAGES: Final = 5



def _env_number(name: str, default: float) -> float:
    try:
        value = float(os.environ.get(name, "") or default)
    except ValueError:
        return default
    return value if math.isfinite(value) and value >= 0 else default  # inf would overflow int() or never expire


@dataclass(frozen=True)
class WalkLimits:
    """What one run may spend on one project's walk. Read per run, so a change of the environment applies at once."""

    api_pages: int      # GraphQL pages per run (0 = no cap)
    budget_s: float     # seconds per run (0 = no budget)
    save_every: int     # pages between saves

    @classmethod
    def from_env(cls) -> WalkLimits:
        return cls(
            api_pages=int(_env_number(PAGES_PER_RUN_ENV, DEFAULT_API_PAGES_PER_RUN)),
            budget_s=_env_number(BUDGET_ENV, DEFAULT_BUDGET_S),
            save_every=max(1, int(_env_number(SAVE_EVERY_ENV, DEFAULT_SAVE_EVERY_PAGES))),
        )


@dataclass(frozen=True)
class WalkState:
    sha: str
    source: str
    page: int
    cursor: str
    virgin: bool
    policy: str
    path: str
    branch: str
    moving_to: str = ""   # a git walk is bringing the part it passed from ``sha`` to this commit (see ``repos``); written first


def policy_fingerprint(policy: Any, exclude_meaning: object, *, rules_known: bool = True) -> str:  # noqa: ANN401
    """A digest of everything that decides which entries a walk keeps: the Include and Exclude entries, the project's linguist
    rules, whether they could be read (unknown rules keep every folder), and the built-in rules version (via the policy object's
    own description). Equal digests mean equal decisions."""
    parts: list[str] = [repr(exclude_meaning)]
    if not rules_known:
        parts.append("r:unknown")  # only then: known rules keep the digest they always had
    parts.extend(f"x:{pattern}" for pattern in sorted(getattr(policy, "exclude_globs", None) or ()))
    parts.extend(f"i:{spec}" for spec in sorted(getattr(policy, "include_specs", None) or ()))
    linguist = getattr(policy, "linguist", None)
    for regex, attrs in getattr(linguist, "rules", ()) or ():
        parts.append(f"l:{getattr(regex, 'pattern', regex)}:{sorted(attrs)}")
    from app.modules.parsers.code_parser.path_policy import BUILTIN_RULES_VERSION
    parts.append(f"b:{BUILTIN_RULES_VERSION}")
    if getattr(policy, "generated_ok", False) is True:
        parts.append("g:1")  # only then: an "off" policy keeps the digest it always had
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()[:24]


async def read_walk(sync_point: SyncPoint, project_id: int | str) -> WalkState | None:
    """The open walk of a project, or None when there is none or it is not one this build understands. Raises when the
    keep-point cannot be read: the caller starts from the first page then (it never invents a position)."""
    stored = await read_code_scheme(sync_point, project_id)
    sha = stored.get("walkSha")
    if not sha or not isinstance(sha, str) or stored.get("walkV") != WALK_VERSION:
        return None
    page, cursor, source = stored.get("walkPage"), stored.get("walkCursor"), stored.get("walkSource")
    if (isinstance(page, bool) or not isinstance(page, int) or page < 0 or not isinstance(cursor, str)
            or source not in (SOURCE_API, SOURCE_GIT) or not isinstance(stored.get("walkVirgin"), bool)):
        return None
    return WalkState(
        sha=sha, source=source, page=page, cursor=cursor, virgin=stored["walkVirgin"],
        policy=str(stored.get("walkPolicy") or ""), path=str(stored.get("walkPath") or ""), branch=str(stored.get("walkBranch") or ""),
        moving_to=str(stored.get("walkMovingTo") or ""),
    )


async def save_walk(sync_point: SyncPoint, project_id: int | str, state: WalkState) -> None:
    await write_code_scheme(
        sync_point, project_id, walkV=WALK_VERSION, walkSha=state.sha, walkSource=state.source, walkPage=state.page,
        walkCursor=state.cursor, walkVirgin=state.virgin, walkPolicy=state.policy, walkPath=state.path, walkBranch=state.branch,
        walkMovingTo=state.moving_to,
    )


async def clear_walk(sync_point: SyncPoint, project_id: int | str) -> None:
    """No walk is open (it finished, or it is not to be continued)."""
    await write_code_scheme(
        sync_point, project_id, walkV=WALK_VERSION, walkSha="", walkSource="", walkPage=0, walkCursor="", walkVirgin=False,
        walkPolicy="", walkPath="", walkBranch="", walkMovingTo="",
    )


def may_continue(
    state: WalkState | None, *, source: str, path: str, branch: str, policy: str, head_sha: str,
) -> bool:
    """Whether ``state`` is a walk this run may continue. Both listings continue at the walk's own commit (the head may have
    moved: the caller diffs from that commit to the head afterwards); a git walk looks for its last written path in the
    listing of the head and starts again when it is not there."""
    del head_sha
    if state is None or state.source != source or state.path != path or state.branch != branch or state.policy != policy:
        return False
    return not (source == SOURCE_API and not state.virgin)


@dataclass
class WalkPlan:
    """What one run's walk may do: the commit it runs at, where it continues (``resume``), and what it may spend."""

    sha: str
    source: str
    path: str
    branch: str
    policy: str
    virgin: bool
    resume: WalkState | None
    limits: WalkLimits
    deadline: float | None      # time.monotonic() value after which the walk stops at the next page boundary
    saved: bool = False         # this run wrote a position (so the finished walk must clear it)
    caught_up: bool = False     # a git walk whose head had moved: the part already walked was brought to this head first

    def state_at(self, page: int, cursor: str) -> WalkState:
        return WalkState(self.sha, self.source, page, cursor, self.virgin, self.policy, self.path, self.branch)
