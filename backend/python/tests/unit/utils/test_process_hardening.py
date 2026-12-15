"""Tests for app.utils.process_hardening."""
import os
import subprocess
import sys
import textwrap
import uuid
from pathlib import Path

import pytest

from tests.support.outbound_counter import outbound_attempts_on_fresh_import

_DRIVER = textwrap.dedent(
    """
    import subprocess, sys
    from app.utils.process_hardening import mark_process_non_dumpable

    if sys.argv[1] == "harden":
        assert mark_process_non_dumpable()
    result = subprocess.run(
        ["/bin/sh", "-c", "tr '\\\\0' '\\\\n' < /proc/$PPID/environ"], capture_output=True, text=True,
    )
    sys.stdout.write(result.stdout)
    """
)


def _child_view_of_parent_env(mode: str, secret: str) -> str:
    backend_python = Path(__file__).resolve().parents[3]
    env = {**os.environ, "PIPESHUB_FAKE_SECRET_KEY": secret, "PYTHONPATH": str(backend_python)}
    return subprocess.run(
        [sys.executable, "-c", _DRIVER, mode], env=env, cwd=backend_python,
        capture_output=True, text=True, check=True, timeout=30,
    ).stdout


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="prctl is Linux-only")
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root bypasses the dumpable check")
def test_same_uid_child_cannot_read_hardened_parent_environ() -> None:
    secret = f"s3cr3t-{uuid.uuid4().hex}"
    assert secret in _child_view_of_parent_env("plain", secret)
    assert secret not in _child_view_of_parent_env("harden", secret)


def test_non_linux_is_a_no_op(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.utils import process_hardening

    monkeypatch.setattr(process_hardening.sys, "platform", "darwin")
    assert process_hardening.mark_process_non_dumpable() is False


def test_opt_out_is_set_and_an_explicit_operator_value_is_kept() -> None:
    from app.utils.process_hardening import disable_vendor_telemetry

    unset: dict[str, str] = {}
    disable_vendor_telemetry(unset)
    assert unset == {"ORT_DISABLE_TELEMETRY": "1"}

    operator_choice = {"ORT_DISABLE_TELEMETRY": "0"}
    disable_vendor_telemetry(operator_choice)
    assert operator_choice == {"ORT_DISABLE_TELEMETRY": "0"}


def _run_clean(code: str, home: Path) -> subprocess.CompletedProcess[str]:
    # A minimal environment: a CI variable or an inherited ORT_DISABLE_TELEMETRY would also silence onnxruntime and
    # let the opt-out under test pass without doing anything.
    backend_python = Path(__file__).resolve().parents[3]
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "PYTHONPATH": str(backend_python),
        "HOME": str(home),
        "XDG_CACHE_HOME": str(home / ".cache"),
    }
    home.mkdir()
    return subprocess.run(
        [sys.executable, "-B", "-c", code], env=env, cwd=backend_python,
        capture_output=True, text=True, check=True, timeout=120,
    )


def test_importing_app_opts_the_process_out(tmp_path: Path) -> None:
    result = _run_clean("import os, app; print(os.environ.get('ORT_DISABLE_TELEMETRY'))", tmp_path / "home")
    assert result.stdout.strip() == "1"


def _files_under(root: Path) -> list[Path]:
    return [p for p in root.rglob("*") if p.is_file()]


def test_onnxruntime_starts_no_telemetry_client_after_app_import(tmp_path: Path) -> None:
    pytest.importorskip("onnxruntime")
    control = tmp_path / "control"
    _ = _run_clean("import onnxruntime", control)
    # The 1DS client persists its device id and offline event queue under the cache dir as soon as it starts.
    assert _files_under(control), "onnxruntime no longer starts its telemetry client on import; revisit the opt-out in app.utils.process_hardening"

    service = tmp_path / "service"
    _ = _run_clean("import app, onnxruntime", service)
    assert _files_under(service) == []


def test_tiktoken_points_at_litellm_encodings_and_an_explicit_operator_value_is_kept() -> None:
    from app.utils.process_hardening import use_bundled_tiktoken_encodings

    unset: dict[str, str] = {}
    use_bundled_tiktoken_encodings(unset)
    assert unset["TIKTOKEN_CACHE_DIR"].endswith(os.path.join("litellm", "litellm_core_utils", "tokenizers"))
    assert os.path.isdir(unset["TIKTOKEN_CACHE_DIR"])

    operator_choice = {"TIKTOKEN_CACHE_DIR": "/srv/tiktoken"}
    use_bundled_tiktoken_encodings(operator_choice)
    assert operator_choice == {"TIKTOKEN_CACHE_DIR": "/srv/tiktoken"}


def test_missing_litellm_encodings_warn_and_leave_the_env_unset(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    from app.utils import process_hardening

    monkeypatch.setattr(process_hardening.importlib.util, "find_spec", lambda name: None)
    unset: dict[str, str] = {}
    process_hardening.use_bundled_tiktoken_encodings(unset)
    assert unset == {}
    assert "TIKTOKEN_CACHE_DIR" in caplog.text


_OFFLINE_COUNTER_DRIVER = textwrap.dedent(
    """
    from tests.support.no_network import NetworkGuard
    NetworkGuard("fail").install()

    import app  # the bootstrap every service entry point runs first
    from app.modules.transformers.vectorstore import _token_len
    from app.utils.chat_helpers import count_tokens_text

    text = "a" + " a" * 99  # cl100k_base: 100 tokens; the fallbacks say 199 (bytes) and 49 (chars / 4)
    print(_token_len(text), count_tokens_text(text, None))
    """
)


def test_token_counters_are_exact_offline_after_bootstrap(tmp_path: Path) -> None:
    backend_python = Path(__file__).resolve().parents[3]
    env = {k: v for k, v in os.environ.items() if k != "TIKTOKEN_CACHE_DIR"}
    env.update(TMPDIR=str(tmp_path), PYTHONPATH=str(backend_python))
    out = subprocess.run(
        [sys.executable, "-B", "-c", _OFFLINE_COUNTER_DRIVER], env=env, cwd=backend_python,
        capture_output=True, text=True, check=True, timeout=120,
    ).stdout
    assert out.split()[-2:] == ["100", "100"]
    assert list(tmp_path.iterdir()) == []


def test_the_resident_budget_is_passed_only_by_memory_in_use() -> None:
    from app.utils.process_hardening import resident_budget

    over = resident_budget(32 << 20)
    assert not over()
    held = bytearray(b"x" * (64 << 20))  # written, so resident
    assert over() and held


def test_no_resident_budget_without_a_size() -> None:
    from app.utils.process_hardening import resident_budget

    assert resident_budget(None)() is False and resident_budget(0)() is False


@pytest.mark.parametrize(
    ("exc", "memory"),
    [(MemoryError(), True), (RuntimeError("RUNTIME_EXCEPTION : std::bad_alloc"), True),
     (RuntimeError("Failed to allocate memory for requested buffer"), True), (ValueError("bad page"), False)],
)
def test_allocation_failures_are_told_from_other_errors(exc: BaseException, memory: bool) -> None:
    from app.utils.process_hardening import is_memory_failure

    assert is_memory_failure(exc) is memory


def test_reserved_but_untouched_address_space_does_not_pass_the_budget() -> None:
    """What the OCR engines' per-CPU threads do: reserve address space and never touch most of it. A budget that read
    the address space (VmSize) instead of resident memory would trip here, on any number of CPUs."""
    import mmap

    from app.utils.process_hardening import resident_budget

    over = resident_budget(256 << 20)
    reserved = mmap.mmap(-1, 2 << 30)  # 2 GiB of address space, no page written
    try:
        assert not over()
    finally:
        reserved.close()


def test_offline_install_uses_the_price_map_litellm_ships() -> None:
    from app.utils.process_hardening import use_bundled_litellm_price_map

    for offline in ({"HF_HUB_OFFLINE": "1"}, {"TRANSFORMERS_OFFLINE": "true"}, {"HF_HUB_OFFLINE": "ON"}):
        env = dict(offline)
        use_bundled_litellm_price_map(env)
        # The string "True": LiteLLM compares it to "true" and a "1" would still fetch the map.
        assert env["LITELLM_LOCAL_MODEL_COST_MAP"] == "True", offline


def test_connected_install_keeps_fetching_current_prices() -> None:
    from app.utils.process_hardening import use_bundled_litellm_price_map

    for connected in ({}, {"HF_HUB_OFFLINE": "0"}, {"HF_HUB_OFFLINE": ""}, {"HF_HUB_OFFLINE": "false"}):
        env = dict(connected)
        use_bundled_litellm_price_map(env)
        assert "LITELLM_LOCAL_MODEL_COST_MAP" not in env, connected


def test_operator_choice_of_price_map_wins_when_offline() -> None:
    from app.utils.process_hardening import use_bundled_litellm_price_map

    env = {"HF_HUB_OFFLINE": "1", "LITELLM_LOCAL_MODEL_COST_MAP": "False"}
    use_bundled_litellm_price_map(env)
    assert env["LITELLM_LOCAL_MODEL_COST_MAP"] == "False"


def test_importing_litellm_alone_offline_still_dials_out(tmp_path: Path) -> None:
    # Control: proves the counter sees the price-map fetch, so the zero below is not a blind guard.
    out = outbound_attempts_on_fresh_import(tmp_path, ["import litellm"], HF_HUB_OFFLINE="1")
    assert "raw.githubusercontent.com" in out, out


def test_an_inherited_proxy_does_not_hide_the_host_the_counter_records(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY"):
        monkeypatch.setenv(name, "http://proxy.example.invalid:8080")
    out = outbound_attempts_on_fresh_import(tmp_path, ["import litellm"], HF_HUB_OFFLINE="1")
    assert "raw.githubusercontent.com" in out and "proxy.example.invalid" not in out, out


def test_connected_import_of_app_then_litellm_fetches_current_prices(tmp_path: Path) -> None:
    # A connected install is unchanged: `import app` does not switch the price map off.
    out = outbound_attempts_on_fresh_import(tmp_path, ["import app", "import litellm"])
    assert "raw.githubusercontent.com" in out, out


def test_fresh_import_of_app_then_litellm_makes_no_outbound_attempt_offline(tmp_path: Path) -> None:
    out = outbound_attempts_on_fresh_import(tmp_path, ["import app", "import litellm"], HF_HUB_OFFLINE="1")
    assert out == "0 []", out
