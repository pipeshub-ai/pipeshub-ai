"""Steps that must finish before a service's message consumers start.

A service's lifespan calls ``run_before_consumers(<service>, container)`` right before it
starts its consumers, so a step registered here (at import time, before the lifespan runs)
is done before the first message is taken. A step that cannot finish yet waits inside the
call: the consumers start only after it returns. One that raises keeps
the consumers from starting: indexing and query fail their start, and connectors, which starts
its consumers in the background, reports unhealthy.
"""

from collections.abc import Awaitable, Callable

BeforeConsumersStep = Callable[[object], Awaitable[None]]

_steps: dict[str, list[BeforeConsumersStep]] = {}


def register_before_consumers(service: str, step: BeforeConsumersStep) -> None:
    """Run ``step(container)`` before ``service`` starts its consumers. Registering the same step twice runs it once."""
    steps = _steps.setdefault(service, [])
    if step not in steps:
        steps.append(step)


async def run_before_consumers(service: str, container: object) -> None:
    """Run every step registered for ``service``, in order of registration."""
    for step in list(_steps.get(service, ())):
        await step(container)


def clear_before_consumers() -> None:
    """Forget every registered step (tests)."""
    _steps.clear()
