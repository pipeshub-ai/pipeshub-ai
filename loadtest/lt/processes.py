"""Which service a process belongs to, and the one builder of the in-container payload.

Stdlib only and free of `lt` imports: `payload()` concatenates this file with
`agent.py` and pipes the result to `python3 -` inside a container, so the
classifier the host tests are the classifier the container runs.

Rules
-----
* A process **matches** a rule from its own argv, looking at argv[0..2] only.
  A substring of the whole command line is not used, so a child that merely
  carries a service's module name in its arguments is not mistaken for it.
* A **main** is the topmost process of its ancestor chain that matches an
  inheritable rule. Everything below a main inherits its label, however deep.
* Wrappers (`watchmedo`, `tini`, `docker-init`, `sh`, `bash`, `env`) never
  match and never stop the search.
* `supervisor` and `sampler` are labels, but are never inherited: the
  supervisor's other children are not the supervisor.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import NamedTuple, Optional

#: python module -> service label. Old module names stay as aliases so an older
#: image still resolves.
MODULE_LABELS = {
    "app.connectors_main": "connector",
    "app.connectors_serve": "connector",
    "app.connector_sync_main": "connector-sync",
    "app.indexing_main": "indexing",
    "app.query_main": "query",
    "app.docling_main": "docling",
    "app.parsing_main": "parsing",
    "app.paid_calls_main": "paid_calls",
    "app.extraction_main": "extraction",
    "app.harness_main": "harness",
    "app.model_gateway_main": "model_gateway",
    "app.kh_read_main": "kh_read",
    "app.embedding_main": "embedding",
    "app.egress_proxy_main": "egress_proxy",
    "app.docker_proxy_main": "docker_proxy",
    "app.sandbox_broker_main": "sandbox_broker",
}

#: Labels that are matched on a process but are not passed down to its children.
NON_INHERITED = ("supervisor", "sampler")

#: Never matched, never a reason to stop looking at the next ancestor.
WRAPPERS = frozenset(
    ("watchmedo", "docker-init", "tini", "sh", "bash", "dash", "ash", "env", "timeout", "nice", "setsid")
)

LABELS = tuple(sorted(set(MODULE_LABELS.values()) | {"slack_bot", "node", "frontend", "supervisor", "sampler"}))


class Label(NamedTuple):
    label: Optional[str]
    main: bool  # True for the topmost process that carries the label


def _argv(cmdline) -> list:
    if not cmdline:
        return []
    return cmdline.split() if isinstance(cmdline, str) else list(cmdline)


def match(cmdline) -> Optional[str]:
    """The label this process's own argv gives it, or None."""
    argv = _argv(cmdline)[:3]
    if not argv:
        return None
    exe = os.path.basename(argv[0])
    head = argv[1:3]
    if any(a.endswith("process_monitor.sh") for a in head):
        return "supervisor"
    if exe in WRAPPERS:
        return None
    if exe.startswith("next-server"):
        return "frontend"
    if exe.startswith("python"):
        if len(argv) >= 2 and argv[1] == "-":
            return "sampler"
        if len(argv) >= 3 and argv[1] == "-m":
            return MODULE_LABELS.get(argv[2])
        return None
    if exe in ("node", "nodejs"):
        if len(argv) < 2:
            return None
        entry = argv[1]
        if "slack-bot" in entry:
            return "slack_bot"
        if "next/dist" in entry:
            return "frontend"
        if entry.endswith("dist/index.js") or "apps/src/index" in entry:
            return "node"
    return None


def classify(cmdline, parent_chain=None) -> Optional[str]:
    """Label for a process. `parent_chain` is its ancestors' command lines,
    root first. With no chain this is the plain argv match."""
    for ancestor in parent_chain or ():
        label = match(ancestor)
        if label and label not in NON_INHERITED:
            return label
    return match(cmdline)


def label_tree(procs: dict) -> dict:
    """`{pid: (ppid, cmdline)}` -> `{pid: Label}`. Cycles and orphans are safe."""
    out: dict = {}

    def resolve(pid: int, seen: tuple) -> Label:
        if pid in out:
            return out[pid]
        ppid, cmdline = procs[pid]
        own = match(cmdline)
        parent = None
        if ppid in procs and ppid not in seen and ppid != pid:
            parent = resolve(ppid, seen + (pid,))
        if parent is not None and parent.label and parent.label not in NON_INHERITED:
            result = Label(parent.label, False)
        elif own and own not in NON_INHERITED:
            result = Label(own, True)
        elif own:
            result = Label(own, True)
        else:
            result = Label(None, False)
        out[pid] = result
        return result

    for pid in procs:
        resolve(pid, ())
    return out


_IMPORT = re.compile(r"^(import \S.*|from \S+ import .+)$")
_FUTURE = "from __future__ import annotations"
_HOST_ONLY = "# host-only"


def payload() -> str:
    """The source piped to `python3 -` in a container: this file, then agent.py.

    One `from __future__` at the very top, each other top-level import once, and
    every line tagged `# host-only` dropped (the agent imports this module by
    name on the host, which cannot work once the two are one script).
    """
    here = Path(__file__).resolve().parent
    seen: set = set()
    body: list = [_FUTURE]
    for name in ("processes.py", "agent.py"):
        for line in (here / name).read_text(encoding="utf-8").splitlines():
            if line.rstrip().endswith(_HOST_ONLY) or line.strip() == _FUTURE:
                continue
            if _IMPORT.match(line):
                if line in seen:
                    continue
                seen.add(line)
            body.append(line)
    return "\n".join(body) + "\n"


# Every line below is tagged host-only: payload() drops them, so the script a pod runs has no second entry point.
if __name__ == "__main__":  # host-only
    # `python3 processes.py | <exec into a pod or container> python3 - 15 3600 /tmp/stop` runs the sampler where
    # the host has no `lt` package to call `payload()` from. `agent.py` alone is not runnable: it imports this
    # module, which the payload inlines.
    import sys  # host-only

    sys.stdout.write(payload())  # host-only
