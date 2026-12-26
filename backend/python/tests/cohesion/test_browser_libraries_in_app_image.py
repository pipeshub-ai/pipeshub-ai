"""The app image built from ``Dockerfile`` holds the system libraries its Chromium links against.

The browser's files are copied from the build stage, which leaves its Debian packages behind. Without them every
launch fails and the web connector falls back to plain HTTP, so the runtime stage installs them and the build checks
that none is missing.
"""

from __future__ import annotations

import re

from tests.cohesion.support import REPO_ROOT


def test_the_runtime_stage_installs_and_checks_the_browsers_system_libraries() -> None:
    text = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8").replace("\\\n", " ")
    runtime = re.split(r"(?m)^FROM\s", text)[-1]
    steps = runtime.splitlines()

    def step(pattern: str) -> int:
        found = [i for i, line in enumerate(steps) if re.match(pattern, line)]
        assert len(found) == 1, f"the runtime stage has {len(found)} steps matching {pattern!r}"
        return found[0]

    packages = step(r"COPY .*site-packages /usr/local/lib/python3\.12/site-packages$")
    browser = step(r"COPY .* /root/\.cache/ms-playwright$")
    install = step(r"RUN .*playwright install-deps chromium")
    assert install > max(packages, browser), "Playwright and the browser must be in the image before the step runs"
    assert re.search(r"ldd .*not found.*exit 1", steps[install]), "the build must fail when a library is missing"
