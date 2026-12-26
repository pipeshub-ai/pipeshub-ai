"""The ``setpriv`` marker of the git cache suites.

``setpriv`` is part of the product image and of CI's runner image, and every git command of the cache runs through it.
Off CI a developer machine without it skips these suites; **on CI (``CI`` set) the tests run and fail**, so a runner
image that lost the binary turns the suite red instead of silently green (a skipped suite is not a pass).
"""

from __future__ import annotations

import os
import shutil

import pytest

needs_setpriv = pytest.mark.skipif(
    shutil.which("setpriv") is None and not os.environ.get("CI"),
    reason="setpriv is part of the product image (CI fails instead of skipping)",
)
