"""Step points of the scope jobs: where the rewrite, the back-fill and the record index writer may be held between two steps.

The product passes nothing and gets `NO_STEPS`, which never waits. A test passes its own `ScopeSteps` (`tests/support/stepped_workers.py`)
to hold a job in one of the in-flight permission states the jobs can be caught in (after a structural commit and before the release; released with roots
pending; a whole-connector back-fill under way) and read the product's answers there. No setting, environment variable or request can
reach this seam: only code that builds a job does.

Steps, in the order a job reaches them (the connector is the second argument):

* ``rewrite.start``: a rewrite read its roots and has released nothing;
* ``rewrite.released``: the release step is done (or was not needed) and no subtree is rewritten yet;
* ``rewrite.page``: before each page of virtual records;
* ``rewrite.index``: before the record index documents of a batch of roots;
* ``rewrite.finish``: every root is rewritten and none has come off the pending list;
* ``backfill.page``: before each page of a back-fill;
* ``record_index.page``: before each page the record index writer builds.
"""

from __future__ import annotations

from typing import Protocol


class ScopeSteps(Protocol):
    async def reached(self, step: str, connector_id: str) -> None:
        """Returns when the job may take the step."""
        ...


class _NoSteps:
    async def reached(self, step: str, connector_id: str) -> None:
        return None


NO_STEPS: ScopeSteps = _NoSteps()
