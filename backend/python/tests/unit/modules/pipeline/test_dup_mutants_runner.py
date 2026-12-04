"""The mutation runner counts a mutant killed only when the named tests ran and failed: a stale test id, a collection error or tests that already
fail on the unmodified source are not kills."""

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.support import dup_mutants


def _runner(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, codes: list[int]) -> tuple[dup_mutants.Mutant, list[str]]:
    target = tmp_path / "product.py"
    target.write_text("x = 1\n")
    monkeypatch.setattr(dup_mutants, "ROOT", tmp_path)
    calls: list[str] = []

    def fake_run(*_a: object, **_k: object) -> SimpleNamespace:
        calls.append(target.read_text())
        return SimpleNamespace(returncode=codes[len(calls) - 1], stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    return dup_mutants.Mutant("MX", "a test mutant", "product.py", (("x = 1", "x = 2"),), ("tests/x.py::test_a",)), calls


@pytest.mark.parametrize(("codes", "killed"), [([0, 1], True), ([0, 0], False), ([0, 2], False), ([0, 4], False), ([0, 5], False), ([1, 1], False), ([2, 1], False)])
def test_only_a_failing_test_on_the_mutated_source_is_a_kill(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, codes: list[int], killed: bool) -> None:
    mutant, calls = _runner(monkeypatch, tmp_path, codes)
    assert dup_mutants.run(mutant) is killed
    assert (tmp_path / "product.py").read_text() == "x = 1\n", "the product file is restored"
    assert calls[0] == "x = 1\n" and (len(calls) == 1 or calls[1] == "x = 2\n"), "the baseline runs on the unmodified source, the mutant on the patched one"
