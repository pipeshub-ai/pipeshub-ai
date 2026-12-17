"""Edition hooks for a service-account agent's own access and the callers an agent route admits.

`get_agent_caller_policy()` returns the policy the running edition installs (see
`app.edition_services.agent_caller_policy`). `AgentCallerPolicy` itself is the
default. The run of every agent is the identified person asking (its ownership,
skills, files and audit; `app.api.middlewares.identified_caller`), and that is
no hook. What the default keeps is a service-account agent's own access: its
actions and MCP servers use the connections stored on the agent, and its
knowledge is searched as its bound service account, else its creator. The route
guard can only refuse more callers, never admit one the identified-caller guard
refuses. An override only replaces what it changes.

Imports here stay lazy: `app.edition_services` imports this module early.
"""

from __future__ import annotations

# A runtime import: FastAPI reads `guard_agent_route`'s annotation to hand it the request.
from fastapi import Request  # noqa: TC002 - read at runtime by FastAPI

__all__ = ["AgentCallerPolicy", "default_agent_caller_policy", "get_agent_caller_policy", "guard_agent_route"]


class AgentCallerPolicy:
    def service_agents_keep_their_own_access(self) -> bool:
        """Whether a service-account agent keeps its own access: the connections stored on the agent for its
        tools, and its bound service account (else its creator) for its knowledge. Otherwise it uses the person
        asking's own connections and knowledge, as any other agent does. Either way the run is that person's.
        Default: yes."""
        return True

    async def guard_route(self, request: Request) -> None:
        """Raise to refuse, on a route that runs an agent and before any work, a caller agents are not
        run for. Default: none is refused."""


_DEFAULT = AgentCallerPolicy()


def default_agent_caller_policy() -> AgentCallerPolicy:
    return _DEFAULT


def get_agent_caller_policy() -> AgentCallerPolicy:
    from app import edition_services

    return edition_services.agent_caller_policy()


async def guard_agent_route(request: Request) -> None:
    """The dependency of every route that runs an agent (`AgentCallerPolicy.guard_route`). It stays
    `async`: FastAPI runs a sync dependency in a worker thread, whose context changes never reach the
    endpoint, so what a check records for the run would be lost."""
    await get_agent_caller_policy().guard_route(request)
