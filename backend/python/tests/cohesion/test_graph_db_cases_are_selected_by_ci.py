"""Every case of ``tests/integration/graph_db`` is selected by a CI job, or listed below with the reason it is not.

A real-graph suite takes its store as a parameter (``neo4j``, ``arango``, ``postgres``). backend-matrix.yml selects the
first two with ``-k``; pg-runtime.yml runs the folder ``graph_db/postgres`` and, of the suites beside it, the files that
scripts/pg_shared_graph_files.py finds and those a step names. So the PostgreSQL cases of a suite that neither has run in no job,
and nothing says so.

The other way round, a file a step names (or matches with a glob) and selects no case of stops that whole step at its
``assert_no_skips.py --collect``, so none of the step's cases run.

The commands are read from the workflows, and pytest's own ``-m`` and ``-k`` rules decide each case, in one collection.
"""

from __future__ import annotations

import glob
import json
import os
import re
import shlex
import subprocess
import sys
from typing import TYPE_CHECKING, Any

import pytest
import yaml

from tests.cohesion.support import PYTHON_ROOT, REPO_ROOT

if TYPE_CHECKING:
    from collections.abc import Iterator

SUITE = "tests/integration/graph_db"
# This module as the collection below loads it. ``__name__`` is ``cohesion.…`` (``tests`` has no ``__init__.py``), which a
# new interpreter started in ``backend/python`` cannot import.
PLUGIN = f"tests.cohesion.{__name__.rpartition('.')[2]}"
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
CASES_OUT = "GRAPH_DB_CASES_OUT"

_OFFLINE = "needs no store: python-integration-offline in unit-test.yml runs it"
_NO_JOB = "its PostgreSQL cases have no job yet"
# What a step fills its list of files with: the script that finds the suites with PostgreSQL cases.
_FINDER = REPO_ROOT / "scripts" / "pg_shared_graph_files.py"
# "<file>" or "<file>::<function>", with "[<word of the case id>]" for some of its cases only -> why no job selects them.
NOT_SELECTED: dict[str, str] = {
    "test_backend_env.py": _OFFLINE,
    "test_claim_writes_real_backends.py::test_every_classified_writer_has_a_recipe_here": _OFFLINE,
    "test_custom_source_graph_writes.py::test_a_custom_source_is_open_to_the_licence_gate": _OFFLINE,
    "test_custom_source_writer.py::test_new_content_waits_while_the_change_log_is_long_and_growing": _OFFLINE,
    "test_custom_source_writer.py::test_removals_get_the_next_turn_before_writes_that_waited_longer": _OFFLINE,
    "test_deletion_log_real_backends.py::test_the_logged_collections_are_the_subjects_of_the_record_index": _OFFLINE,
    "test_stored_row_equality.py::test_the_scenarios_cover_the_states_the_classifier_distinguishes": _OFFLINE,
    "test_linear_label_groups_real_backends.py[postgres]": _NO_JOB,
    "test_confluence_cloud_recreated_account_real_backends.py": "no job yet: neither its ids nor its name say neo4j",
    "test_graph_memory_limit_real_neo4j.py": "by hand, on a server started at the small memory preset",
    "test_replace_edges_to_memory_real_neo4j.py": "by hand, on a server started at the small memory preset",
    "test_merge_people_real_backends.py::test_a_batch_of_moves_reads_no_further_than_its_limit": "no job yet: its id does not name the store",
    "test_people_lookup_real_backends.py::test_broad_prefix_at_scale": "a stress case, by hand",
    "test_commenters_simulator_gate.py": "by hand, against the connectors simulator (rtest-remote.sh --sim), which no job serves",
    "test_joint_connector_simulator.py": "by hand, against the connectors simulator (rtest-remote.sh --sim), which no job serves",
    "test_github_label_values_simulator.py": "by hand, against the connectors simulator (rtest-remote.sh --sim), which no job serves",
}


def _commands(run: str) -> Iterator[list[str]]:
    """Each pytest selection of a workflow step: a bash array ``name=(...)`` or the arguments of a ``pytest`` command."""
    if found := re.search(rf"mapfile -t (\w+) < <\(python3 \S*{re.escape(_FINDER.name)}\"?\)", run):
        files = subprocess.run([sys.executable, str(_FINDER)], cwd=PYTHON_ROOT, capture_output=True, text=True, check=True).stdout.split()
        assert files, f"{_FINDER.name} finds no file"
        run = run.replace(f'"${{{found[1]}[@]}}"', " ".join(files))
    text = re.sub(r"\\\n", " ", re.sub(r"\$\{\{.*?\}\}|\$\{?\w+\}?", "X", re.sub(r"(?m)(^|\s)#.*$", "", run)))
    # What a step adds to an array afterwards. An -m or -k taken from a variable (X here) says nothing, so it is left out.
    added: dict[str, list[str]] = {}
    for more in re.finditer(r"""(\w+)\+=\(((?:"[^"\n]*"|'[^'\n]*'|[^)"'\n])*)\)""", text):
        words = shlex.split(more[2])
        if words[1:] != ["X"]:
            added.setdefault(more[1], []).extend(words)
    for start in re.finditer(r"(\w+)=\((?=\s*tests/)|\bpytest (?=.*tests/)", text):
        lexer = shlex.shlex(text[start.end():], posix=True, punctuation_chars="()")
        lexer.whitespace_split = True
        if not start.group().endswith("("):
            lexer.whitespace = " \t"
        words = []
        for word in lexer:
            if word.startswith((")", "\n")):
                break
            words.append(word.split("\n", 1)[0])
            if "\n" in word:
                break
        yield words + added.get(start[1], [])


def _selection(words: list[str]) -> dict[str, Any] | None:
    paths, ignore, marks, names = [], [], [], []
    rest = iter(words)
    for word in rest:
        if word == "-m":
            marks.append(next(rest))
        elif word == "-k":
            names.append(next(rest))
        elif word.startswith("--ignore="):
            ignore.append(word.partition("=")[2])
        elif word.startswith("tests/"):
            path, _, case = word.partition("::")
            found = sorted(glob.glob(path, root_dir=PYTHON_ROOT))
            paths += [f"{p}::{case}" if case else p for p in found]
    if not any(p.startswith(SUITE) for p in paths):
        return None
    return {"paths": paths, "ignore": ignore, "m": marks[-1] if marks else "", "k": names[-1] if names else ""}


def _graph_jobs() -> Iterator[dict[str, Any]]:
    """backend-matrix's graph shards: the files scripts/graph_shards.py finds, ``-m`` of the run step, ``-k`` of the job."""
    text = (WORKFLOWS / "backend-matrix.yml").read_text(encoding="utf-8")
    marks = re.search(r'^\s*MARKS="(.+)"$', text, re.MULTILINE)
    assert marks, "backend-matrix.yml no longer sets MARKS: read the graph jobs' -m from where it is now"
    for job in yaml.safe_load(text)["jobs"]["backend"]["strategy"]["matrix"]["include"]:
        if job["suite"] == "graph" and job.get("shard"):
            files = subprocess.run([sys.executable, str(REPO_ROOT / "scripts" / "graph_shards.py"), job["shard"]],
                                   capture_output=True, text=True, check=True).stdout.split()
            yield {"paths": files, "ignore": [], "m": marks[1], "k": job["select"]}


def selections() -> list[dict[str, Any]]:
    """What the CI jobs select of the suite, without the job that runs on a bare runner, where a case that needs a store skips."""
    found = list(_graph_jobs())
    for path in sorted(WORKFLOWS.glob("*.yml")):
        for name, job in (yaml.safe_load(path.read_text(encoding="utf-8")).get("jobs") or {}).items():
            if name == "python-integration-offline":
                continue
            for step in job.get("steps") or []:
                found += [{**s, "step": step.get("name")} for words in _commands(step.get("run") or "") if (s := _selection(words))]
    return found


def _under(node: str, path: str) -> bool:
    file = node.partition("::")[0]
    return node == path or node.startswith((f"{path}::", f"{path}[")) or file == path or file.startswith(f"{path.rstrip('/')}/")


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """As a plugin of the collection below: writes each case no job selects."""
    if not (out := os.environ.get(CASES_OUT)):
        return
    from _pytest.mark import KeywordMatcher, MarkMatcher
    from _pytest.mark.expression import Expression

    jobs = [(s, *(Expression.compile(s[f]) if s[f] else None for f in "mk")) for s in selections()]
    unselected = []
    empty = {(p, s["k"]) for s, _, _ in jobs if s.get("step") for p in s["paths"] if p.startswith(f"{SUITE}/") and p.endswith(".py")}
    for item in items:
        marks, names = MarkMatcher.from_markers(item.iter_markers()), KeywordMatcher.from_item(item)
        if not any(
            any(_under(item.nodeid, p) for p in job["paths"]) and not any(_under(item.nodeid, p) for p in job["ignore"])
            and (m is None or m.evaluate(marks)) and (k is None or k.evaluate(names))
            for job, m, k in jobs
        ):
            unselected.append(item.nodeid)
        file = item.nodeid.partition("::")[0]
        empty -= {(file, job["k"]) for job, m, k in jobs if (file, job["k"]) in empty and file in job["paths"]
                  and (m is None or m.evaluate(marks)) and (k is None or k.evaluate(names))}
    with open(out, "w", encoding="utf-8") as f:
        json.dump({"collected": len(items), "unselected": unselected, "empty": sorted(empty)}, f)


def _covers(entry: str, node: str) -> bool:
    name, _, word = entry.partition("[")
    case = node.removeprefix(f"{SUITE}/")
    if not (case.startswith((f"{name}::", f"{name}[")) or case == name):
        return False
    return not word or word.rstrip("]") in re.split(r"[-\[\]]", case.partition("[")[2])


def test_what_a_step_adds_to_a_selection_is_part_of_it() -> None:
    step = '''sel=(
  tests/integration/graph_db
)
if [ -n "$K" ]; then sel+=(-k "$K"); fi
sel+=(-m "integration and not redis_restart")
'''
    assert list(_commands(step)) == [["tests/integration/graph_db", "-m", "integration and not redis_restart"]]


@pytest.fixture(scope="module")
def cases(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    out = tmp_path_factory.mktemp("cases") / "cases.json"
    run = subprocess.run(
        [sys.executable, "-m", "pytest", SUITE, "--collect-only", "-q", "-p", "no:cacheprovider", "-p", PLUGIN],
        cwd=PYTHON_ROOT, env={**os.environ, CASES_OUT: str(out)}, capture_output=True, text=True, check=False,
    )
    assert run.returncode == 0, f"{SUITE} does not collect:\n{run.stdout[-3000:]}{run.stderr[-3000:]}"
    result = json.loads(out.read_text(encoding="utf-8"))
    assert result["collected"], "nothing was collected"
    return result


@pytest.mark.timeout(600)
def test_a_step_selects_a_case_of_every_file_it_names(cases: dict[str, Any]) -> None:
    assert not cases["empty"], (
        "a CI step names these files (or its glob matches them) and its -k and -m select none of their cases, so the step fails before "
        f"it runs any. Name a file for one store test_neo4j_... or test_arango_..., out of the glob: {cases['empty']}"
    )


@pytest.mark.timeout(600)
def test_every_graph_db_case_is_selected_by_a_ci_job(cases: dict[str, Any]) -> None:
    result = cases
    missing = [n for n in result["unselected"] if not any(_covers(e, n) for e in NOT_SELECTED)]
    assert not missing, (
        f"{len(missing)} cases run in no CI job. Give the file a job (PostgreSQL cases: scripts/pg_shared_graph_files.py finds the files for pg-runtime.yml, "
        "step 'PostgreSQL cases of the shared graph suites'), or to NOT_SELECTED with the reason:\n"
        + "\n".join(missing[:60])
    )
    stale = [e for e in NOT_SELECTED if not any(_covers(e, n) for n in result["unselected"])]
    assert not stale, f"a job selects these now, or they are gone: take them out of NOT_SELECTED: {stale}"
