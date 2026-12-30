"""CG04: a result cut to the MCP size cap still says where to continue.

The routes cap every answer at ``MAX_RESULT_CHARS`` (``fit_to_budget``). A read
or a neighbour page that the cap cuts must end on a whole row (a whole line of
source, a whole neighbour) and its ``next`` must point at the first row it did
not return: an agent that follows ``next`` sees every row exactly once.
"""

import json
import re
from collections.abc import Callable

from app.agents.actions.code_graph import read
from app.agents.actions.code_graph.neighbours import page_note
from app.agents.actions.code_graph.text_lines import TextLines
from app.api.routes import code_graph as routes

CAP = routes.MAX_RESULT_CHARS
LINE = "    value = compute_something(argument_one, argument_two)  # filler"  # 68 chars, like real code


def _record(spans: list[tuple[int, int]], line: str = LINE) -> dict:
    blocks = []
    for start, end in spans:
        text = "\n".join(f"{line} {n}" for n in range(start, end + 1)) + "\n"
        blocks.append({"code_metadata": {"start_line": start, "end_line": end, "qualified_name": f"function:f{start}",
                                         "kind": "function"}, "data": {"text": text}})
    return {"block_containers": {"blocks": blocks}}


def _lines_shown(out: dict) -> list[int]:
    shown = []
    for block in out.get("blocks") or ([out] if isinstance(out.get("code"), str) else []):
        code = block["code"]
        count = len(code.rstrip("\n").split("\n")) if code else 0
        shown += range(block["start_line"], block["start_line"] + count)
    return shown


def _whole_file(record: dict, span: tuple[int, int] | None = None) -> dict:
    return read._file_code(record, "a.py", "c", span, read.DEFAULT_MAX_LINES)


def _follow(first: dict, again: Callable[[tuple[int, int]], dict]) -> list[int]:
    """Every line number returned by following `next` from `first` until it stops."""
    out, seen = routes.fit_to_budget(first), []
    for _ in range(50):
        assert len(json.dumps(out, default=str)) <= CAP
        seen += _lines_shown(out)
        hint = re.search(r"lines='(\d+)-(\d+)'", out.get("next") or "")
        if hint is None:
            return seen
        out = routes.fit_to_budget(again((int(hint.group(1)), int(hint.group(2)))))
    raise AssertionError("next never stopped")


def test_a_whole_file_read_cut_for_size_says_where_to_continue() -> None:
    # 20 functions of 30 lines: inside the 600-line default, over the character cap.
    record = _record([(1 + 30 * i, 30 * (i + 1)) for i in range(20)])
    first = read._file_code(record, "a.py", "c", None, read.DEFAULT_MAX_LINES)
    seen = _follow(first, lambda span: read._file_code(record, "a.py", "c", span, read.DEFAULT_MAX_LINES))
    assert seen == list(range(1, 601))


def test_one_span_over_the_cap_is_cut_to_whole_lines_not_dropped() -> None:
    # A 600-line class: the whole-file read keeps it whole, and the cap must not drop it to nothing.
    record = _record([(1, 600)])
    first = read._file_code(record, "a.py", "c", None, read.DEFAULT_MAX_LINES)
    seen = _follow(first, lambda span: read._file_code(record, "a.py", "c", span, read.DEFAULT_MAX_LINES))
    assert seen == list(range(1, 601))


def test_a_line_range_read_cut_for_size_continues_from_the_last_line_shown() -> None:
    record = _record([(1, 1000)])
    first = read._file_code(record, "a.py", "c", (1, 1000), read.DEFAULT_MAX_LINES)
    seen = _follow(first, lambda span: read._file_code(record, "a.py", "c", span, read.DEFAULT_MAX_LINES))
    assert seen == list(range(1, 1001))


def test_an_indexed_text_read_cut_for_size_continues_from_the_last_line_shown() -> None:
    text = TextLines(lines={n: f"{LINE} {n}" for n in range(1, 1001)}, exact=True)
    first = read._text_code(text, "a.txt", "c", None, read.DEFAULT_MAX_LINES)
    seen = _follow(first, lambda span: read._text_code(text, "a.txt", "c", span, read.DEFAULT_MAX_LINES))
    assert seen == list(range(1, 1001))


def test_a_symbol_read_cut_for_size_ends_on_a_whole_line_and_says_where_to_continue() -> None:
    code = "\n".join(f"{LINE} {n}" for n in range(100, 700))
    out = routes.fit_to_budget({"qualified_name": "class:Big", "start_line": 100, "end_line": 699, "code": code})
    assert len(json.dumps(out)) <= CAP and out["truncated"] is True
    shown = _lines_shown(out)
    assert out["code"].split("\n")[-1] == f"{LINE} {shown[-1]}"  # a whole source line, no marker text in the code
    assert f"lines='{shown[-1] + 1}-699'" in out["next"]


def _neighbour_page(offset: int, limit: int, total: int) -> dict:
    """A get_neighbour page as neighbours.py builds it (same `next` wording)."""
    rows = [{"file_path": f"src/pkg/module_{i}.py", "qualified_name": f"function:caller_number_{i}",
             "relation": "CALLS", "direction": "inbound", "line": i, "signature": "x" * 400}
            for i in range(offset, min(total, offset + limit))]
    out = {"connector_id": "c", "neighbors": rows, **({"offset": offset} if offset else {}), "total": total,
           "truncated": total > offset + limit}
    if total > offset + limit:
        out["next"] = page_note(offset, offset + len(rows), total)
    return out


def test_a_neighbour_page_cut_for_size_continues_at_the_first_row_not_shown() -> None:
    total, limit, offset, seen = 400, 200, 0, []
    for _ in range(50):
        out = routes.fit_to_budget(_neighbour_page(offset, limit, total))
        assert len(json.dumps(out)) <= CAP
        seen += [r["line"] for r in out["neighbors"]]
        hint = re.search(r"offset=(\d+)", out.get("next") or "")
        if hint is None:
            break
        offset = int(hint.group(1))
    assert seen == list(range(total))


def test_the_last_neighbour_page_cut_for_size_still_says_how_to_continue() -> None:
    # The tool's own page holds every row (no `next`), but the cap drops some: the rest must stay reachable.
    out = routes.fit_to_budget(_neighbour_page(0, 200, 150))
    assert out["truncated"] is True
    assert f"offset={len(out['neighbors'])}" in (out.get("next") or "")


def _giant(line_no: int = 1) -> dict:
    """A minified line far longer than the cap."""
    return {"code_metadata": {"start_line": line_no, "end_line": line_no, "qualified_name": None, "kind": "text"},
            "data": {"text": "x" * 50_000 + "\n"}}


def test_the_tail_past_the_600_line_budget_is_reached() -> None:
    record = _record([(1 + 30 * i, 30 * (i + 1)) for i in range(40)])  # 1,200 lines
    assert _follow(_whole_file(record), lambda span: _whole_file(record, span)) == list(range(1, 1201))


def test_the_last_cut_answer_has_no_next() -> None:
    record = _record([(1 + 30 * i, 30 * (i + 1)) for i in range(20)])
    out = routes.fit_to_budget(_whole_file(record))
    while hint := re.search(r"lines='(\d+)-(\d+)'", out.get("next") or ""):
        out = routes.fit_to_budget(_whole_file(record, (int(hint[1]), int(hint[2]))))
    assert "next" not in out
    assert out["blocks"][-1]["end_line"] == 600


def test_a_one_line_file_longer_than_the_cap_shows_a_prefix_and_says_so() -> None:
    out = routes.fit_to_budget(_whole_file({"block_containers": {"blocks": [_giant()]}}))
    assert len(json.dumps(out)) <= CAP and out["truncated"] is True
    (block,) = out["blocks"]
    assert block["start_line"] == block["end_line"] == 1 and block["code"] == "x" * len(block["code"])
    assert "next" not in out  # the line is the whole file: there is no range after it
    assert "Line 1 is longer than the result size" in out["note"]


def test_a_giant_first_line_continues_at_the_line_after_it() -> None:
    record = {"block_containers": {"blocks": [_giant(), *_record([(2 + 30 * i, 31 + 30 * i) for i in range(30)])
                                              ["block_containers"]["blocks"]]}}  # line 1 giant, then 2-901
    out = routes.fit_to_budget(_whole_file(record))
    assert len(json.dumps(out)) <= CAP and _lines_shown(out) == [1]
    seen = _follow(_whole_file(record, (2, 901)), lambda span: _whole_file(record, span))
    assert re.search(r"lines='(\d+)-", out["next"])[1] == "2" and seen == list(range(2, 902))


def test_a_giant_line_inside_a_range_is_reached_on_whole_lines_first() -> None:
    lines = {n: f"{LINE} {n}" for n in range(1, 101)} | {50: "x" * 50_000}
    text = TextLines(lines=lines, exact=True)
    out = routes.fit_to_budget(read._text_code(text, "a.txt", "c", (1, 100), read.DEFAULT_MAX_LINES))
    assert _lines_shown(out) == list(range(1, 50)) and "lines='50-100'" in out["next"] and "note" in out
    assert "longer than the result size" not in out["note"]
    out = routes.fit_to_budget(read._text_code(text, "a.txt", "c", (50, 100), read.DEFAULT_MAX_LINES))
    assert _lines_shown(out) == [50] and "lines='51-100'" in out["next"]
    assert "Line 50 is longer than the result size" in out["note"]


def test_a_cut_paged_list_never_keeps_the_next_written_before_the_cut() -> None:
    # No row fits and none can be cut to lines: the answer is empty, and the tool's `next` would skip it.
    rows = [{"start_line": 1, "end_line": 1, "code": None, "blob": "x" * 50_000}]
    out = routes.fit_to_budget({"blocks": rows, "next": "Stopped at line 1 of 9. Continue with lines='2-9'."})
    assert out["blocks"] == [] and out["truncated"] is True and "next" not in out


def test_a_neighbour_row_bigger_than_the_cap_is_skipped_not_looped_on() -> None:
    rows = [{"file_path": "a.py", "qualified_name": "f", "signature": "x" * (CAP + 10)}] + \
           [{"file_path": "b.py", "qualified_name": f"g{i}"} for i in range(5)]
    out = routes.fit_to_budget({"neighbors": rows, "offset": 10, "total": 30, "truncated": True,
                                "next": page_note(10, 16, 30)})
    assert len(json.dumps(out)) <= CAP and out["neighbors"] == []
    assert out["next"] == "Neighbour 11 of 30 is too large to return. Continue with offset=11 (same arguments) for the rest."


def test_cap_notes_after_the_page_note_survive() -> None:
    note = "The walk hit its traversal cap, so `total` is a lower bound."
    rows = [{"file_path": f"m{i}.py", "line": i, "signature": "x" * 400} for i in range(200)]
    out = routes.fit_to_budget({"neighbors": rows, "total": 400, "truncated": True, "fanout_capped": True,
                                "next": f"{page_note(0, 200, 400)} {note}"})
    assert out["next"] == f"{page_note(0, len(out['neighbors']), 400)} {note}"


def test_cap_notes_survive_on_a_last_page_with_no_page_note() -> None:
    note = "The walk stopped scanning a node's edges before the end."
    rows = [{"file_path": f"m{i}.py", "line": i, "signature": "x" * 400} for i in range(150)]
    out = routes.fit_to_budget({"neighbors": rows, "total": 150, "truncated": True, "incomplete": True,
                                "next": note})
    assert out["next"] == f"{page_note(0, len(out['neighbors']), 150)} {note}"


def test_a_non_paged_list_keeps_the_longest_prefix_that_fits() -> None:
    # impacted_files has its own fitter (its `next` is replaced: CG08); impacted_tests is cut the generic way.
    files = [{"file_path": f"src/f{i}.py", "why": "y" * 100} for i in range(1000)]
    out = routes.fit_to_budget({"impacted_tests": files, "note": "n"})
    k = len(out["impacted_tests"])
    assert out["impacted_tests"] == files[:k] and out["omitted_for_size"] == {"impacted_tests": 1000 - k}
    assert "next" not in out
    assert len(json.dumps({**out, "impacted_tests": files[:k + 1]})) > CAP  # one more row would not fit


def test_non_ascii_code_fits_in_what_the_client_gets() -> None:
    record = _record([(1, 600)], line="    名前 = '日本語のコメント'  # 注釈 🙂")
    assert _follow(_whole_file(record), lambda span: _whole_file(record, span)) == list(range(1, 601))
    assert len(json.dumps(routes.fit_to_budget(_whole_file(record)), ensure_ascii=False)) <= CAP  # JSONResponse


def test_a_symbol_cut_says_to_read_the_rest_without_qualified_name() -> None:
    # read_code answers a qualified_name before it looks at `lines`.
    code = "\n".join(f"{LINE} {n}" for n in range(100, 700))
    out = routes.fit_to_budget({"file_path": "a.py", "qualified_name": "class:Big", "start_line": 100,
                                "end_line": 699, "code": code})
    assert out["next"].endswith("-699' and no qualified_name.")
    assert out["end_line"] == _lines_shown(out)[-1]


def test_each_read_next_matches_the_route_regex() -> None:
    record = _record([(1 + 30 * i, 30 * (i + 1)) for i in range(40)])
    text = TextLines(lines=dict.fromkeys(range(1, 1001), "x"), exact=True)
    nexts = [_whole_file(record)["next"], _whole_file(record, (1, 1200))["next"],
             read._text_code(text, "a.txt", "c", None, read.DEFAULT_MAX_LINES)["next"]]
    assert [routes._NEXT_LINES.search(n)[1] for n in nexts] == ["1200", "1200", "1000"]


def test_a_line_range_with_gaps_is_one_block_per_run_and_followed_once() -> None:
    record = _record([(1, 300), (400, 1000)])  # 301-399 are in no span
    assert [(b["start_line"], b["end_line"]) for b in _whole_file(record, (290, 410))["blocks"]] == \
        [(290, 300), (400, 410)]
    seen = _follow(_whole_file(record, (1, 1000)), lambda span: _whole_file(record, span))
    assert seen == [n for n in range(1, 1001) if not 300 < n < 400]


def test_omitted_for_size_counts_the_blocks_left_out() -> None:
    first = _whole_file(_record([(1 + 30 * i, 30 * (i + 1)) for i in range(20)]))
    out = routes.fit_to_budget(first)
    assert out["omitted_for_size"] == {"blocks": len(first["blocks"]) - len(out["blocks"])}


def test_a_clipped_block_says_its_own_last_line() -> None:
    out = routes.fit_to_budget(_whole_file(_record([(1, 600)])))
    (block,) = out["blocks"]
    assert block["end_line"] == block["start_line"] + len(block["code"].split("\n")) - 1
    assert f"lines='{block['end_line'] + 1}-600'" in out["next"]


# Implementation-review probes (each kills a mutant the tests above let survive).

def _size(value: dict) -> int:
    return len(json.dumps(value, default=str))


def test_a_text_read_asked_past_the_end_continues_to_the_last_line_of_the_file() -> None:  # review R02
    text = TextLines(lines={n: f"{LINE} {n}" for n in range(1, 1001)}, exact=True)
    out = routes.fit_to_budget(read._text_code(text, "a.txt", "c", (1, 5000), read.DEFAULT_MAX_LINES))
    assert re.search(r"lines='\d+-1000'", out["next"]), out["next"]


def test_a_skipped_neighbour_row_keeps_the_cap_notes() -> None:  # review R04
    page = {"neighbors": [{"line": 0, "signature": "x" * 40_000}, {"line": 1}], "total": 2, "truncated": True,
            "incomplete": True, "next": "The walk stopped scanning a node's edges before the end."}
    out = routes.fit_to_budget(page)
    assert out["neighbors"] == [] and "offset=1" in out["next"] and "stopped scanning" in out["next"]


def test_the_last_neighbour_row_too_large_has_no_next() -> None:  # review R10
    page = {"neighbors": [{"line": 4, "signature": "x" * 40_000}], "offset": 4, "total": 5, "truncated": True}
    out = routes.fit_to_budget(page)
    assert out["neighbors"] == [] and out["truncated"] is True and "next" not in out
    assert out["note"] == "Neighbour 5 of 5 is too large to return."


def test_a_giant_non_ascii_line_shows_as_many_characters_as_the_note_says() -> None:  # review R05
    record = {"block_containers": {"blocks": [{"code_metadata": {"start_line": 1, "end_line": 1}, "data": {
        "text": "é" * 20_000 + "\n"}}]}}
    out = routes.fit_to_budget(read._file_code(record, "a.py", "c", None, read.DEFAULT_MAX_LINES))
    shown = out["blocks"][0]["code"]
    count = int(re.search(r"first (\d+) of", out["note"]).group(1))
    assert shown == "é" * count and _size(out) <= CAP


def test_a_one_line_gap_splits_the_range_into_two_blocks() -> None:  # review R09
    record = _record([(1, 10), (12, 20)])
    out = read._file_code(record, "a.py", "c", (1, 20), read.DEFAULT_MAX_LINES)
    assert [(b["start_line"], b["end_line"]) for b in out["blocks"]] == [(1, 10), (12, 20)]


def test_a_prefix_that_fits_exactly_is_kept() -> None:  # review R11
    rows = [{"path": f"f{i}.py", "pad": "y" * 300} for i in range(200)]
    first = routes.fit_to_budget({"impacted_files": rows}, max_chars=20_000)
    kept = len(first["impacted_files"])
    again = routes.fit_to_budget({"impacted_files": rows}, max_chars=_size(first))
    assert len(again["impacted_files"]) == kept


def test_the_blocks_after_a_first_block_cut_to_lines_are_counted() -> None:  # review R13
    record = _record([(1, 600), (601, 610), (611, 620)])
    out = routes.fit_to_budget(read._file_code(record, "a.py", "c", None, 1000))
    assert len(out["blocks"]) == 1 and out["omitted_for_size"] == {"blocks": 2}


def test_a_char_cut_keeps_the_tools_own_note() -> None:  # review R15
    text = TextLines(lines={1: "x" * 50_000}, exact=True)
    raw = read._text_code(text, "a.txt", "c", None, read.DEFAULT_MAX_LINES)
    out = routes.fit_to_budget(raw)
    assert raw["note"] and out["note"].startswith(raw["note"]) and "longer than the result size" in out["note"]


def test_a_page_two_neighbour_skip_keeps_no_stale_page_note() -> None:
    rows = [{"line": 200, "signature": "x" * 40_000}, {"line": 201}]
    page = {"neighbors": rows, "offset": 200, "total": 400, "truncated": True,
            "next": page_note(200, 202, 400)}
    out = routes.fit_to_budget(page)
    assert out["next"].count("offset=") == 1 and "offset=201" in out["next"]


def test_symbol_cut_shows_whole_lines_ending_where_next_starts() -> None:
    code = "\n".join(f"{LINE} {n}" for n in range(10, 1010))
    out = routes.fit_to_budget({"qualified_name": "q", "start_line": 10, "end_line": 1009, "code": code})
    assert out["end_line"] == _lines_shown(out)[-1]
    assert f"lines='{out['end_line'] + 1}-1009' and no qualified_name" in out["next"]


# CodeRabbit review on the PR.

def test_a_gap_longer_than_the_read_size_does_not_end_the_read() -> None:
    record = _record([(1, 300), (1000, 1299)])  # 301-999 are in no span: more than the 600-line read size
    seen = _follow(_whole_file(record), lambda span: _whole_file(record, span))
    assert seen == [*range(1, 301), *range(1000, 1300)]


def test_two_lists_over_the_cap_are_both_cut() -> None:
    rows = [{"path": f"src/{'deep/' * 30}entry_{i}"} for i in range(200)]  # each list alone is over the cap
    out = routes.fit_to_budget({"directories": rows, "files": [{**r, "size": 1} for r in rows]})
    assert _size(out) <= CAP and out["truncated"] is True
    assert out["omitted_for_size"]["files"] == 200 and 0 < out["omitted_for_size"]["directories"] < 200


def test_a_cut_never_stops_on_a_blank_line() -> None:
    # The MCP renderer drops a span's final newline, so a cut ending on a blank would hide that line.
    code = "\n".join(f"{LINE} {n}" if n % 2 else "" for n in range(100, 1300))
    out = routes.fit_to_budget({"qualified_name": "class:Big", "start_line": 100, "end_line": 1299, "code": code})
    assert out["code"].split("\n")[-1] != ""
    assert f"lines='{out['end_line'] + 1}-1299'" in out["next"]


def test_a_chain_over_the_cap_is_cut_with_its_rows_not_instead_of_them() -> None:  # review round 2
    def page(offset: int) -> dict:
        rows = [{"line": i, "file_path": "a.py", "qualified_name": f"method:{'q' * 150}{i}", "relation": "METHOD"}
                for i in range(offset, 200)]
        return {"neighbors": rows, **({"offset": offset} if offset else {}), "total": 200, "truncated": False,
                "chain": [{k: r[k] for k in ("file_path", "qualified_name", "relation")} for r in rows]}

    assert _size({"chain": page(0)["chain"]}) > CAP  # the chain alone is over the cap
    offset, seen = 0, []
    for _ in range(20):
        out = routes.fit_to_budget(page(offset))
        assert _size(out) <= CAP and out["neighbors"]
        assert [c["qualified_name"] for c in out["chain"]] == [r["qualified_name"] for r in out["neighbors"]]
        seen += [r["line"] for r in out["neighbors"]]
        hint = re.search(r"offset=(\d+)", out.get("next") or "")
        if hint is None:
            break
        offset = int(hint.group(1))
    assert seen == list(range(200))
