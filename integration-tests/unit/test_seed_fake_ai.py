"""``perf/seed_fake_ai.py`` runs as a script from the repository, so it must find the benchmark's helpers on its own."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "perf" / "seed_fake_ai.py"


def test_the_script_imports_the_client_with_no_pythonpath() -> None:
    code = (
        "import runpy, sys; sys.path[:] = [p for p in sys.path if not p.endswith(('helper', 'integration-tests'))]; "
        f"mod = runpy.run_path({str(SCRIPT)!r}, run_name='seed'); client, bench = mod['_load'](); "
        "print(client.__name__, hasattr(bench, 'register_fake_ai'))"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd="/", env={"PATH": "/usr/bin:/bin"})
    assert done.returncode == 0, done.stderr[-600:]
    assert done.stdout.split() == ["PipeshubClient", "True"]
