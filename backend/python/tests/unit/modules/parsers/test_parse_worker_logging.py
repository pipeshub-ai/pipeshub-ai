"""A parse worker logs the way its service does, so a job's warnings reach the service's output with their level,
time and fields, not as bare text."""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]


def test_a_job_s_warning_in_a_worker_has_its_level_and_fields() -> None:
    script = textwrap.dedent("""
        import logging
        from app.modules.parsers import parse_worker
        parse_worker._log_like_the_service()
        # create_logger routes the console handler through the service's formatter (fields, redaction): not only
        # the import's bare handler.
        assert all(getattr(h, "_pipeshub_provider_routed", False) for h in logging.getLogger().handlers)
        logging.getLogger("app.modules.ocr.preflight").warning("ocr.preflight_page_tree_mismatch", extra={"pages": 3})
    """)
    done = subprocess.run([sys.executable, "-c", script], cwd=ROOT, capture_output=True, text=True, timeout=120,
                          check=False, env={"PATH": "/usr/bin:/bin", "LOG_FORMAT": "json"})

    assert done.returncode == 0, done.stderr[-2000:]
    [line] = [json.loads(line) for line in done.stdout.splitlines() if "ocr.preflight_page_tree_mismatch" in line]
    assert (line["level"], line["pages"], line["logger"]) == ("warning", 3, "app.modules.ocr.preflight")
    assert "timestamp" in line
    assert done.stderr.strip() == ""
