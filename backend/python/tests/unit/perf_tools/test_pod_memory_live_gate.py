"""The live-gate judge of the parse pod's memory guard (run against a real pod)."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import httpx
import pytest  # noqa: TC002

SPEC = importlib.util.spec_from_file_location(
    "live_gate", Path(__file__).resolve().parents[2] / "perf" / "parse_bench" / "pod_memory" / "live_gate.py"
)
gate = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(gate)


def _client(answers: list[httpx.Response]) -> httpx.Client:
    it = iter(answers)
    return httpx.Client(transport=httpx.MockTransport(lambda request: next(it)))


def _ok() -> httpx.Response:
    return httpx.Response(200, json={"success": True})


def _full() -> httpx.Response:
    return httpx.Response(
        429, headers={"Retry-After": "3"},
        json={"error": {"code": "PARSE_BACKPRESSURE", "details": {"reason": "pod_memory"}}},
    )


def test_a_429_is_waited_out_by_its_retry_after_and_counted(tmp_path: Path) -> None:
    f = tmp_path / "a.pdf"
    f.write_bytes(b"%PDF")
    slept: list[float] = []
    now = [0.0]

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds

    result = gate.post_one(_client([_full(), _full(), _ok()]), "http://x", f, None, 900, sleep=sleep, clock=lambda: now[0])
    assert result["status"] == 200 and result["tries"] == 3 and slept == [3.0, 3.0]
    assert result["reasons"] == ["pod_memory", "pod_memory"]


def test_a_429_that_outlasts_the_wait_is_reported_as_429(tmp_path: Path) -> None:
    f = tmp_path / "a.pdf"
    f.write_bytes(b"%PDF")
    now = [0.0]

    def sleep(seconds: float) -> None:
        now[0] += seconds

    result = gate.post_one(_client([_full()] * 50), "http://x", f, None, 10, sleep=sleep, clock=lambda: now[0])
    assert result["status"] == 429


def test_a_sleep_that_ends_after_the_budget_starts_no_retry(tmp_path: Path) -> None:
    f = tmp_path / "a.pdf"
    f.write_bytes(b"%PDF")
    now = [0.0]

    def late_sleep(seconds: float) -> None:
        now[0] += seconds + 8  # Retry-After 3 fits a 10 s budget, but the thread resumes at 11 s

    result = gate.post_one(_client([_full(), _ok()]), "http://x", f, None, 10, sleep=late_sleep, clock=lambda: now[0])
    assert result["status"] == 429 and result["tries"] == 1


def test_a_dropped_connection_is_a_failure_whatever_the_profile() -> None:
    results = [{"file": "a.pdf", "status": None, "error": "ConnectError"}]
    for profile in gate.PROFILES[:-1]:
        assert gate.judge(results, profile, 0, 0)["verdict"] == "fail"


def test_an_oom_kill_inside_the_container_fails_every_profile() -> None:
    results = [{"file": "a.pdf", "status": 200}]
    for profile in gate.PROFILES[:-1]:
        assert gate.judge(results, profile, 0, 1)["verdict"] == "fail"


def test_a_5xx_fails_every_profile() -> None:
    for profile in gate.PROFILES[:-1]:
        assert gate.judge([{"file": "a.pdf", "status": 500}], profile, 0, 0)["verdict"] == "fail"


def test_idle_2560_requires_every_file_to_be_parsed() -> None:
    assert gate.judge([{"file": "a", "status": 200}], "every-file-200", 0, 0)["verdict"] == "pass"
    assert gate.judge([{"file": "a", "status": 422}], "every-file-200", 0, 0)["verdict"] == "fail"
    assert gate.judge([{"file": "a", "status": 429}], "every-file-200", 0, 0)["verdict"] == "fail"


def test_below_the_minimum_the_three_answers_pass_and_nothing_else() -> None:
    answers = [
        {"file": "a", "status": 200},
        {"file": "b", "status": 429, "reasons": ["pod_memory"]},
        {"file": "c", "status": 422, "code": "POD_MEMORY_TOO_SMALL"},
    ]
    assert gate.judge(answers, "one-at-a-time-below-minimum", 0, 0)["verdict"] == "pass"


def test_a_refusal_counts_only_when_it_is_the_memory_guards() -> None:
    profile = "one-at-a-time-below-minimum"
    assert gate.judge([{"file": "a", "status": 422, "code": "PARSE_FAILED"}], profile, 0, 0)["verdict"] == "fail"
    assert gate.judge([{"file": "a", "status": 422}], profile, 0, 0)["verdict"] == "fail"
    assert gate.judge([{"file": "a", "status": 429, "reasons": ["gate_timeout"]}], profile, 0, 0)["verdict"] == "fail"
    assert gate.judge([{"file": "a", "status": 429}], profile, 0, 0)["verdict"] == "fail"


def test_no_try_starts_after_the_wait_budget(tmp_path: Path) -> None:
    f = tmp_path / "a.pdf"
    f.write_bytes(b"%PDF")
    now = [0.0]

    def sleep(seconds: float) -> None:
        now[0] += seconds

    result = gate.post_one(_client([_full(), _full(), _full(), _full(), _ok()]), "http://x", f, None, 10, sleep=sleep, clock=lambda: now[0])
    assert result["status"] == 429 and result["tries"] == 4 and result["seconds"] <= 10


def test_at_the_minimum_a_terminal_answer_fails() -> None:
    assert gate.judge([{"file": "a", "status": 422}], "at-minimum", 0, 0)["verdict"] == "fail"


def test_a_restart_or_a_new_docling_start_fails_every_profile_but_the_control() -> None:
    ok = [{"file": "a.pdf", "status": 200, "kind": "pdf"}]
    for profile in gate.PROFILES[:-1]:
        assert gate.judge(ok, profile, 0, 0, restarts_before=1, restarts_after=2)["verdict"] == "fail", profile
        assert gate.judge(ok, profile, 0, 0, start_id_before="a", start_id_after="b")["verdict"] == "fail", profile


def test_the_control_passes_and_says_whether_a_kill_was_reproduced() -> None:
    ok = [{"file": "a.pdf", "status": 200, "kind": "pdf"}]
    assert gate.judge(ok, "control", 0, 0)["kill_reproduced"] is False
    assert gate.judge(ok, "control", 0, 2)["kill_reproduced"] is True
    assert gate.judge(ok, "control", 0, 0, restarts_before=0, restarts_after=1)["kill_reproduced"] is True
    assert gate.judge(ok, "control", 0, 2)["verdict"] == "pass"


def test_the_tiny_pod_profile_wants_422_with_a_sentence_for_pdf_and_docx_and_200_for_the_rest() -> None:
    good = [
        {"file": "a.pdf", "kind": "pdf", "status": 422, "code": "POD_MEMORY_TOO_SMALL", "user_reason": True},
        {"file": "b.docx", "kind": "docx", "status": 422, "code": "POD_MEMORY_TOO_SMALL", "user_reason": True},
        {"file": "c.xlsx", "kind": "xlsx", "status": 200},
    ]
    assert gate.judge(good, "tiny-1536", 0, 0)["verdict"] == "pass"
    assert gate.judge([{**good[0], "user_reason": False}], "tiny-1536", 0, 0)["verdict"] == "fail"
    assert gate.judge([{**good[0], "status": 200}], "tiny-1536", 0, 0)["verdict"] == "fail"
    assert gate.judge([{**good[2], "status": 422}], "tiny-1536", 0, 0)["verdict"] == "fail"


def test_the_office_extensions_get_their_real_mime_types(tmp_path: Path) -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.content.decode("latin-1"))
        return _ok()

    client = httpx.Client(transport=httpx.MockTransport(handler))
    for name in ("a.docx", "a.xlsx", "a.pptx", "a.pdf"):
        f = tmp_path / name
        f.write_bytes(b"x")
        gate.post_one(client, "http://x", f, None, 10)
    assert "wordprocessingml" in seen[0] and "spreadsheetml" in seen[1] and "presentationml" in seen[2] and "application/pdf" in seen[3]


def test_run_then_judge_through_the_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    (tmp_path / "a.pdf").write_bytes(b"%PDF")
    out = tmp_path / "r.jsonl"
    real = httpx.Client

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"pod_memory": {"settled_bytes": 7, "persistently_full": False}, "start_id": "s1"})
        return _ok()

    monkeypatch.setattr(gate.httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(handler), **{k: v for k, v in kw.items() if k != "transport"}))
    assert gate.main(["run", "--url", "http://x", "--corpus", str(tmp_path), "--out", str(out), "--health-url", "http://x", "--docling-url", "http://d"]) == 0
    capsys.readouterr()
    code = gate.main(["judge", "--results", str(out), "--profile", "every-file-200", "--oom-before", "5", "--oom-after", "5",
                      "--restarts-before", "0", "--restarts-after", "0", "--start-id-before", "s1"])
    last = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert code == 0 and last["verdict"] == "pass" and last["highest_settled_bytes"] == 7
    code = gate.main(["judge", "--results", str(out), "--profile", "every-file-200", "--oom-before", "5", "--oom-after", "6",
                      "--restarts-before", "0", "--restarts-after", "0"])
    assert code == 1


def test_judge_does_not_pass_with_nothing_checked() -> None:
    assert gate.judge([], "every-file-200", 0, 0)["verdict"] == "fail"
    ok = [{"file": "a.pdf", "status": 200, "kind": "pdf"}]
    assert gate.judge(ok, "every-file-200", 0, 0, restarts_before=None, restarts_after=None)["verdict"] == "fail"
    down = gate.judge(ok, "every-file-200", 0, 0, restarts_before=0, restarts_after=0, start_id_before="abc", start_id_after=None)
    assert down["verdict"] == "fail" and any("start_id" in p for p in down["problems"])
    good = gate.judge(ok, "every-file-200", 0, 0, restarts_before=0, restarts_after=0, start_id_before="abc", start_id_after="abc")
    assert good["verdict"] == "pass" and good["checks_run"] == ["oom_kill delta", "restart count", "Docling start_id"]


def test_the_judge_step_requires_the_restart_counts_on_the_command_line(tmp_path: Path) -> None:
    out = tmp_path / "r.jsonl"
    out.write_text(json.dumps({"file": "a.pdf", "kind": "pdf", "status": 200}) + "\n")
    code = gate.main(["judge", "--results", str(out), "--profile", "every-file-200", "--oom-before", "0", "--oom-after", "0"])
    assert code == 1


def test_the_control_fails_on_nothing_posted_and_run_refuses_an_empty_corpus(tmp_path: Path) -> None:
    assert gate.judge([], "control", 0, 0)["verdict"] == "fail"
    empty = tmp_path / "empty"
    empty.mkdir()
    assert gate.main(["run", "--url", "http://x", "--corpus", str(empty), "--out", str(tmp_path / "o.jsonl")]) == 1


def test_the_recycle_probe_turns_recycled_conversions_on_as_the_service_does() -> None:
    """The probe builds the registry without the service's startup: unless it sets the recycled flag itself, its DOCX
    converts in the measuring process and the reclaim it measures has no worker to retire."""
    source = (Path(gate.__file__).parent / "recycle_probe.py").read_text()
    enable = source.index("pm.enable_recycled_conversions(pm.recycled_local_docling())")
    assert enable < source.index("await parser.parse(docx")
