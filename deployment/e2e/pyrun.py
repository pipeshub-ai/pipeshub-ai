"""Runs a module of this tree's backend/python (or a script) in python:3.12-slim without the app image.

The tree is mounted at /app/python and a Python 3.12 venv's site-packages at /site. ``addsitedir``
(not a plain path entry) so the venv's ``.pth`` files apply as they do in the image.
"""

import os
import runpy
import site
import sys

sys.path.insert(0, "/app/python")
site.addsitedir("/site")
target, sys.argv = sys.argv[1], sys.argv[1:]
if os.environ.get("E2E_DASHBOARDS") == "1":
    # Whether a build serves dashboards is a constant in its code, which no setting changes. This lane tests the feature
    # before a build has it on, so it changes the constant here, in the stack's processes only (run.sh does it for Node).
    from app.modules.dashboards import availability

    availability.DASHBOARDS_AVAILABLE = True
    if target in {"app.query_main", "app.harness_main"}:
        # The tools a chat suggests a dashboard with, held back by a constant of their own: the two processes that run a chat's loop.
        from app.agents.actions.dashboards import tools

        tools.TOOLS_OFFERED = True
if target.endswith(".py"):
    runpy.run_path(target, run_name="__main__")
else:
    runpy.run_module(target, run_name="__main__", alter_sys=True)
