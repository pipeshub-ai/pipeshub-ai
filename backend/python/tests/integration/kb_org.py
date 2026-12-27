"""Run a knowledge-base service's calls with an organization bound, as a request does.

The service reads the caller in the org the request is bound to, and reads no user where none is bound. A test that
drives the service directly binds the org of the world it built, once, here.
"""

from __future__ import annotations

import functools
import inspect
from typing import Any

from app.core.org_context import for_org, peek


def bound_to_org(service: Any, org_id: str) -> Any:  # noqa: ANN401
    """``service``, with each coroutine method of its class run inside ``for_org(org_id)``."""
    for name, _ in inspect.getmembers(type(service), inspect.iscoroutinefunction):
        method = getattr(service, name)

        @functools.wraps(method)
        async def call(*args: Any, _method: Any = method, **kwargs: Any) -> Any:  # noqa: ANN401
            if peek() is not None:  # a request already bound to an org: the call runs in it
                return await _method(*args, **kwargs)
            with for_org(org_id, job="it"):
                return await _method(*args, **kwargs)

        setattr(service, name, call)
    return service
