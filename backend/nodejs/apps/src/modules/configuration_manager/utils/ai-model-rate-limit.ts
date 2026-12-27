import { isDeepStrictEqual } from 'util';

import type { AIModelConfiguration } from '../types/ai-models.types';
import { withoutDefaultSignIn } from './model-sign-in';

const RATE_LIMIT_KEY = 'rateLimit';

const withoutRateLimit = (
  configuration: Record<string, unknown> | undefined,
): Record<string, unknown> => {
  const { [RATE_LIMIT_KEY]: _omitted, ...rest } = configuration ?? {};
  return rest;
};

/** What an update would store for the model, to compare with what is stored. */
export type AIModelUpdate = {
  configuration: Record<string, unknown>;
  isDefault: boolean;
  isMultimodal: boolean;
  isReasoning: boolean;
  contextLength?: number | null;
};

/**
 * True when an update changes the model's `rateLimit` and nothing else.
 *
 * Such a save is a setting change, not a different model or endpoint, so it
 * does not need the provider probe, which can itself be refused while the
 * provider is limiting requests (the moment an admin most needs to set a
 * lower limit). Anything else, including a flip of the default, keeps the
 * probe: the caller compares the active model before and after for that.
 */
export function isRateLimitOnlyUpdate(
  stored: AIModelConfiguration,
  update: AIModelUpdate,
): boolean {
  const storedConfiguration = stored.configuration as
    Record<string, unknown> | undefined;
  if (
    !isDeepStrictEqual(
      withoutDefaultSignIn(
        stored.provider,
        withoutRateLimit(storedConfiguration),
      ),
      withoutDefaultSignIn(
        stored.provider,
        withoutRateLimit(update.configuration),
      ),
    )
  ) {
    return false;
  }
  if (
    stored.isDefault !== update.isDefault ||
    stored.isMultimodal !== update.isMultimodal ||
    stored.isReasoning !== update.isReasoning ||
    (stored.contextLength || null) !== (update.contextLength || null)
  ) {
    return false;
  }
  return !isDeepStrictEqual(
    storedConfiguration?.[RATE_LIMIT_KEY],
    update.configuration[RATE_LIMIT_KEY],
  );
}
