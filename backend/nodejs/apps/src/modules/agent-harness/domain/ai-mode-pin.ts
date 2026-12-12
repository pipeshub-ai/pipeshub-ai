import {
  isAiMode,
  isPrivateMode,
  policyFor,
  PRIVATE_MODES,
  type AiMode,
} from '../../ai_mode/contract';
import type { PolicyLayer } from '../contracts/generated/core/policy/policy-layer';

/** What an org's AI mode allows a run: the policy layer's `aiMode` section (`aiMode.*` dimensions). */
export type AiModeSection = NonNullable<PolicyLayer['aiMode']>;

const sectionOf = (mode: AiMode): AiModeSection => {
  const policy = policyFor(mode);
  return { locality: policy.locality, builtAgents: policy.builtAgents };
};

/** The strictest Private mode's section: what a stored mode this release cannot read pins, never cloud's. */
const STRICTEST: AiModeSection = sectionOf(PRIVATE_MODES[0] as AiMode);

/**
 * The `aiMode` section a run is pinned and narrowed by, from the org's stored
 * AI models document and the deployment's Private floor (`PIPESHUB_AI_MODE`).
 * `null` when neither says anything: the org's pins and live layer then carry
 * no `aiMode.*` row and keep the bytes they had before modes existed. A floor
 * beats a stored cloud mode; a stored mode this release does not know pins the
 * strictest Private mode, so an unreadable mode never reads as cloud.
 */
export function aiModeSection(
  aiModels: unknown,
  floor: AiMode | null,
): AiModeSection | null {
  const raw =
    aiModels !== null && typeof aiModels === 'object'
      ? (aiModels as { aiMode?: unknown }).aiMode
      : undefined;
  if (raw === undefined || raw === null) {
    return floor !== null ? sectionOf(floor) : null;
  }
  const mode =
    typeof raw === 'object' ? (raw as { mode?: unknown }).mode : undefined;
  if (!isAiMode(mode)) return STRICTEST;
  if (floor !== null && !isPrivateMode(mode)) return sectionOf(floor);
  return sectionOf(mode);
}
