"""Every caller of ``RetrievalService.search_with_filters`` in ``app/`` is either reviewed
(``edition_services.review_retrieved`` sees what it found before any of it is shown) or listed here as exempt, with
the reason. A new caller that is in neither list fails this test, so a new way for retrieved records to reach the
model cannot skip the review by being forgotten.
"""

from __future__ import annotations

import ast
import runpy
from pathlib import Path

APP = Path(__file__).absolute().parents[4] / "app"

#: file (relative to ``app/``) -> the call sites in it. Each file calls ``review_call`` on what they find.
REVIEWED = {
    "agents/actions/knowledge_graph/ops/search.py": 1,
    "agents/actions/knowledge_graph/ops/timeline.py": 1,
    # The first search, and the narrowed second search the review can ask for.
    "agents/chat_modes/prefetch.py": 2,
}

#: file -> (call sites, why none of what it finds is shown to the model unreviewed).
EXEMPT = {
    "api/routes/search.py": (
        3, "the public search and retrieve routes, and the search's passages of the records named as its query: a "
           "person's own API call, whose response bytes are the contract",
    ),
    "api/routes/entity_tools.py": (
        1, "the public entity-tools route: a person's own API call, not an agent's tool result",
    ),
    "agents/actions/code_graph/semantic.py": (
        1, "semantic search over a code index: it returns code symbols, not records of the knowledge base",
    ),
    "utils/record_block_selection.py": (
        1, "reads the passages of a record the caller already holds, to cut it to the blocks asked for",
    ),
    "agents/actions/knowledge_graph/ops/record_query.py": (
        2, "the recall check and the text step of an exact record query: the recall check's hits only name records the "
           "query may have missed, and the text step's only rank records; what is shown is the query's own rows after "
           "their access check, and the passages go to the match judge alone",
    ),
    "agents/agent_loop/pre_run_questions.py": (
        1, "the check before a turn runs: its hits only decide whether to ask, a question may offer only records "
           "its own search or the prefetch admitted, and none of its text reaches the model",
    ),
}

DEFINING = {"modules/retrieval/retrieval_service.py"}

# A tree that has callers of its own lists them in ``search_callers_extra.py``, beside this file, as
# ``EXTRA_EXEMPT`` (the same shape as ``EXEMPT``); a listed file that is absent is not an error.
_EXTRA = Path(__file__).with_name("search_callers_extra.py")
EXTRA_EXEMPT: dict[str, tuple[int, str]] = (
    runpy.run_path(str(_EXTRA)).get("EXTRA_EXEMPT", {}) if _EXTRA.exists() else {}
)
EXEMPT = {**EXEMPT, **EXTRA_EXEMPT}


def call_sites(root: Path) -> dict[str, int]:
    """Files under ``root`` that call a ``search_with_filters`` attribute, with the number of calls."""
    found: dict[str, int] = {}
    for path in root.rglob("*.py"):
        relative = path.relative_to(root).as_posix()
        if relative in DEFINING:
            continue
        source = path.read_text(encoding="utf-8-sig")
        if "search_with_filters" not in source:
            continue
        tree = ast.parse(source)
        # A wrapper that implements ``search_with_filters`` itself and hands the call on is not a caller of its own.
        delegating = {
            id(inner)
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "search_with_filters"
            for inner in ast.walk(node)
        }
        count = sum(
            1 for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr == "search_with_filters" and id(node) not in delegating
        )
        if count:
            found[relative] = count
    return found


def problems(found: dict[str, int], reviewed_text: dict[str, str]) -> list[str]:
    out: list[str] = []
    for relative, count in sorted(found.items()):
        if relative in REVIEWED:
            if count != REVIEWED[relative]:
                out.append(f"{relative}: {count} call sites, {REVIEWED[relative]} reviewed")
            if "review_call(" not in reviewed_text.get(relative, ""):
                out.append(f"{relative}: listed as reviewed but never calls review_call")
        elif relative in EXEMPT:
            if count != EXEMPT[relative][0]:
                out.append(f"{relative}: {count} call sites, {EXEMPT[relative][0]} exempt")
        else:
            out.append(f"{relative}: a caller of search_with_filters that is neither reviewed nor exempt")
    out.extend(
        f"{relative}: listed but no longer calls search_with_filters"
        for relative in sorted({*REVIEWED, *EXEMPT} - found.keys() - set(EXTRA_EXEMPT))
    )
    return out


def test_every_caller_of_the_search_is_reviewed_or_exempt_with_a_reason() -> None:
    found = call_sites(APP)
    text = {relative: (APP / relative).read_text(encoding="utf-8") for relative in REVIEWED}
    assert problems(found, text) == []
    assert all(reason.strip() for _, reason in EXEMPT.values())


def test_a_new_caller_that_is_in_neither_list_fails(tmp_path: Path) -> None:
    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "new_tool.py").write_text(
        "async def run(service):\n    return await service.search_with_filters(queries=['q'])\n",
    )
    found = call_sites(tmp_path)
    assert problems(found, {}) == [
        "agents/new_tool.py: a caller of search_with_filters that is neither reviewed nor exempt",
        *[f"{relative}: listed but no longer calls search_with_filters" for relative in sorted({*REVIEWED, *EXEMPT} - set(EXTRA_EXEMPT))],
    ]


def test_a_reviewed_file_that_gains_an_unreviewed_second_call_fails(tmp_path: Path) -> None:
    for relative, count in REVIEWED.items():
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("review_call(x)\n" + "service.search_with_filters(q)\n" * (count + (relative.endswith("search.py"))))
    found = call_sites(tmp_path)
    out = problems(found, {relative: (tmp_path / relative).read_text() for relative in REVIEWED})
    assert any("search.py: 2 call sites, 1 reviewed" in line for line in out)


def test_a_reviewed_file_that_stops_calling_the_review_fails(tmp_path: Path) -> None:
    for relative, count in REVIEWED.items():
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("service.search_with_filters(q)\n" * count)
    out = problems(call_sites(tmp_path), {relative: (tmp_path / relative).read_text() for relative in REVIEWED})
    assert sum("never calls review_call" in line for line in out) == len(REVIEWED)


def test_a_wrapper_that_implements_the_search_and_hands_the_call_on_is_not_a_caller(tmp_path: Path) -> None:
    (tmp_path / "wrapper.py").write_text(
        "class Memo:\n    async def search_with_filters(self, **kw):\n"
        "        return await self._service.search_with_filters(**kw)\n",
    )
    assert call_sites(tmp_path) == {}


# --- the first-turn search -------------------------------------------------------------------------------------
# ``prefetch_retrieval`` reviews what it found only when it is given the request's state (``review_context``). A
# caller that leaves it out runs an unreviewed knowledge search, and what that finds can still reach a person or the
# model (a question's options, a context). Every caller, durable runs' included, passes it.

#: file (relative to ``app/``) -> the calls of ``prefetch_retrieval`` in it that are exempt, with the reason.
PREFETCH_EXEMPT: dict[str, tuple[int, str]] = {}


def prefetch_call_sites(root: Path) -> dict[str, list[tuple[int, bool]]]:
    """Per file under ``root``: each call of a function named ``prefetch_retrieval`` as (line, passes ``review_context``)."""
    found: dict[str, list[tuple[int, bool]]] = {}
    for path in root.rglob("*.py"):
        source = path.read_text(encoding="utf-8-sig")
        if "prefetch_retrieval(" not in source:
            continue
        calls = []
        for node in ast.walk(ast.parse(source)):
            if not isinstance(node, ast.Call):
                continue
            name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
            if name == "prefetch_retrieval":
                calls.append((node.lineno, any(k.arg == "review_context" for k in node.keywords)))
        if calls:
            found[path.relative_to(root).as_posix()] = calls
    return found


def unreviewed_prefetch_calls(found: dict[str, list[tuple[int, bool]]]) -> list[str]:
    out = []
    for relative, calls in sorted(found.items()):
        if relative in PREFETCH_EXEMPT:
            continue
        out.extend(f"{relative}:{line}" for line, passes in calls if not passes)
    return out


def test_every_first_turn_search_is_given_the_requests_state() -> None:
    assert unreviewed_prefetch_calls(prefetch_call_sites(APP)) == []


def test_the_durable_runs_own_first_turn_search_is_among_the_callers_checked() -> None:
    found = prefetch_call_sites(APP)
    assert "harness/assembly/grounding_gate.py" in found
    assert "agents/chat_modes/setup.py" in found


def test_a_first_turn_search_without_the_requests_state_fails(tmp_path: Path) -> None:
    (tmp_path / "harness").mkdir()
    (tmp_path / "harness" / "probe.py").write_text(
        "async def run(q):\n    return await prefetch_retrieval(query=q, force=True)\n",
    )
    (tmp_path / "harness" / "reviewed.py").write_text(
        "async def run(q, s):\n    return await prefetch_retrieval(query=q, review_context=s)\n",
    )
    assert unreviewed_prefetch_calls(prefetch_call_sites(tmp_path)) == ["harness/probe.py:2"]


def test_a_durable_runs_own_unreviewed_search_fails(tmp_path: Path) -> None:
    (tmp_path / "harness" / "assembly").mkdir(parents=True)
    (tmp_path / "harness" / "assembly" / "probe.py").write_text(
        "async def run(service):\n    return await service.search_with_filters(queries=['q'])\n",
    )
    assert "harness/assembly/probe.py: a caller of search_with_filters that is neither reviewed nor exempt" in problems(
        call_sites(tmp_path), {},
    )
