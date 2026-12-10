"""What an organization's AI mode lets indexing do.

A Private mode turns model-backed indexing steps off (``IndexingPolicy``) and bounds the calls of the steps it keeps
(``EndpointBudget``). A step that is off is skipped, never failed, and where it leaves a status the reason is
``ai_mode[<steps>]: ...`` (``policy.ai_mode_reason``), so a later re-run of skipped steps can find it. A mode that
cannot be decided refuses as ``app.ai_mode.errors.for_indexing`` says: a settings outage is retried, a mode this
release does not know fails with a reason an admin can act on. Nothing is sent on a guess.

The contract's override keys this module reads: ``indexing.classify``, ``indexing.imageDescription``,
``indexing.knowledge``, ``indexing.ner`` and ``indexing.tableLlm`` (through the resolver's policy, as the
``IndexingPolicy`` fields). ``indexing.relations`` is carried but no step here reads it yet.

Each service that makes indexing model calls (indexing, parsing, Extraction) installs one gate when it starts
(``install_indexing_gate``). Where none is installed nothing is gated, which is today's behaviour; cloud, and an org
with no stored mode, read the same way through the gate.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, fields
from typing import TYPE_CHECKING, Final

from app.ai_mode.budget import UNCHANGED, BudgetProbe, EndpointBudget, budget_for
from app.ai_mode.contract import env_deployment_floor, load_contract
from app.ai_mode.policy import IndexingPolicy
from app.ai_mode.resolver import AiModeResolver, ResolvedMode
from app.core.org_context import bound_org_id
from app.modules.pipeline.policy import (
    DEFAULT_POLICY,
    PipelinePolicy,
    ai_mode_reason,
    parse_ai_mode_reason,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

    from app.config.configuration_service import ConfigurationService

logger = logging.getLogger(__name__)

# The model-backed indexing steps, named as the ``IndexingPolicy`` fields.
CLASSIFY: Final = "classify"
IMAGE_DESCRIPTION: Final = "image_description"
# The model tier of entity resolution: merging taxonomy names the exact and vector tiers left unresolved.
KNOWLEDGE: Final = "knowledge"
NER: Final = "ner"
# No indexing step in this repository reads it yet.
RELATIONS: Final = "relations"
TABLE_LLM: Final = "table_llm"
SITES: Final = tuple(field.name for field in fields(IndexingPolicy))

# Pipeline stage -> the step it runs.
STAGE_STEPS: Final = {"classify": CLASSIFY, "entities": NER}

__all__ = [
    "CLASSIFY", "IMAGE_DESCRIPTION", "KNOWLEDGE", "NER", "RELATIONS", "SITES", "STAGE_STEPS", "TABLE_LLM",
    "IndexingMode", "IndexingModeGate", "ai_mode_reason", "indexing_allows", "indexing_mode",
    "install_indexing_gate", "installed_indexing_gate", "parse_ai_mode_reason", "reset_indexing_gate",
    "set_indexing_gate",
]

_ALL_ON: Final = IndexingPolicy(**dict.fromkeys(SITES, True))


@dataclass(frozen=True)
class IndexingMode:
    mode: str
    private: bool
    steps: IndexingPolicy
    budget: EndpointBudget

    def allows(self, site: str) -> bool:
        return bool(getattr(self.steps, site))

    @property
    def off(self) -> tuple[str, ...]:
        return tuple(sorted(site for site in SITES if not self.allows(site)))

    def pipeline_policy(self) -> PipelinePolicy:
        off = {stage: step for stage, step in STAGE_STEPS.items() if not self.allows(step)}
        if not off:
            return DEFAULT_POLICY
        return PipelinePolicy(
            classification=self.allows(CLASSIFY), named_entities=self.allows(NER), ai_mode_off=off,
        )


UNGATED: Final = IndexingMode("cloud", False, _ALL_ON, UNCHANGED)


async def _mode_of(resolved: ResolvedMode, model_key: str | None, probe: BudgetProbe | None) -> IndexingMode:
    return IndexingMode(
        resolved.mode, resolved.private, resolved.policy.indexing, await budget_for(resolved, model_key, probe),
    )


class IndexingModeGate:
    """Reads an org's mode through the shared resolver (cheap while its cached read is fresh)."""

    def __init__(self, resolver: AiModeResolver, probe: BudgetProbe | None = None) -> None:
        self.resolver = resolver
        self.probe = probe

    async def mode_for(self, org_id: str, *, model_key: str | None = None) -> IndexingMode:
        """Raises ``AISettingsUnavailableError`` (retry) or ``AiModeNotUnderstoodError`` (terminal) when the mode
        cannot be decided."""
        return await _mode_of(await self.resolver.resolve_for_indexing(org_id), model_key, self.probe)

    async def pipeline_policy(self, org_id: str) -> PipelinePolicy:
        return (await self.mode_for(org_id)).pipeline_policy()

    async def dispatch_policy(self, org_id: str) -> PipelinePolicy:
        """The policy stages are dispatched under. It never raises: dispatch runs after the record is searchable, and
        a settings blip there must not fail the record. An undecidable mode dispatches as today; the stage worker reads
        the mode again before any model call and refuses there (``pipeline_policy``)."""
        try:
            return await self.pipeline_policy(org_id)
        except Exception as exc:
            logger.warning(
                "ai_mode.dispatch_policy_unavailable", extra={"org_id": org_id, "error_type": type(exc).__name__}
            )
            return DEFAULT_POLICY


_lock = threading.Lock()
_installed: dict[str, IndexingModeGate] = {}


def install_indexing_gate(config_service: ConfigurationService) -> IndexingModeGate:
    """The process's gate, built on first call. An invalid ``PIPESHUB_AI_MODE`` raises here, at start-up."""
    with _lock:
        if "gate" not in _installed:
            from app.ai_mode.probe import CapsBudgetProbe
            from app.ai_mode.runtime import shared_resolver

            _installed["gate"] = IndexingModeGate(shared_resolver(config_service), CapsBudgetProbe(config_service))
        return _installed["gate"]


def installed_indexing_gate() -> IndexingModeGate | None:
    return _installed.get("gate")


def set_indexing_gate(gate: IndexingModeGate | None) -> None:
    """Replace the process's gate (tests)."""
    with _lock:
        _installed.clear()
        if gate is not None:
            _installed["gate"] = gate


def reset_indexing_gate() -> None:
    set_indexing_gate(None)


async def _floor_mode(gate: IndexingModeGate) -> IndexingMode:
    """No org to read for: only the deployment's Private floor applies."""
    floor = env_deployment_floor()
    contract = load_contract()
    if floor is None or not contract.is_private(floor):
        return UNGATED
    resolved = ResolvedMode(floor, contract.policy(floor), "env", True, None, contract.version, {})
    return await _mode_of(resolved, None, gate.probe)


async def indexing_mode(org_id: str | None = None, *, model_key: str | None = None) -> IndexingMode:
    """The mode indexing runs under for ``org_id`` (default: the org bound to the work in flight)."""
    gate = installed_indexing_gate()
    if gate is None:
        return UNGATED
    org = org_id or bound_org_id()
    if org is None:
        return await _floor_mode(gate)
    return await gate.mode_for(org, model_key=model_key)


async def indexing_allows(site: str, org_id: str | None = None) -> bool:
    return (await indexing_mode(org_id)).allows(site)


def skipped_steps(mode: IndexingMode, candidates: Iterable[str]) -> tuple[str, ...]:
    return tuple(sorted(site for site in candidates if not mode.allows(site)))
