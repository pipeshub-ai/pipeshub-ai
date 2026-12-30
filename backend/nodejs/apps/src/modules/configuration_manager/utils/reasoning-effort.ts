import { REASONING_EFFORT_VALUES } from '../../enterprise_search/constants/constants';

type Configuration = Record<string, unknown> | null | undefined;

const CUSTOM_EFFORT_PATTERN = /^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$/;

export const TWO_EFFORTS_SET =
  'Set either a default reasoning effort or a custom one, not both.';

const text = (value: unknown): string =>
  typeof value === 'string' ? value.trim() : '';

/**
 * Why a value cannot be a model's custom effort. Empty means none is set. Spaces around it are refused, not trimmed:
 * it is stored, returned and sent as received.
 */
export function customEffortProblem(value: unknown): string | undefined {
  if (value == null || value === '') return undefined;
  const effort = typeof value === 'string' ? value : '';
  if (!CUSTOM_EFFORT_PATTERN.test(effort)) {
    return 'Custom reasoning effort can be up to 32 letters, digits, dots, dashes or underscores, starting with a letter or digit.';
  }
  return effort.toLowerCase() === 'none'
    ? 'Custom reasoning effort cannot be none: some models call tools wrongly without thinking.'
    : undefined;
}

export const hasCustomEffort = (configuration: Configuration): boolean =>
  text(configuration?.customReasoningEffort) !== '';

export const hasTwoEfforts = (configuration: Configuration): boolean =>
  hasCustomEffort(configuration) &&
  text(configuration?.defaultReasoningEffort) !== '';

/**
 * `stored` as the base of an update: a model has a level or a custom effort, so setting one replaces the other,
 * and so does going back to the platform default with a blank level.
 */
export function withoutReplacedEffort(
  stored: Record<string, unknown>,
  incoming: Record<string, unknown>,
): Record<string, unknown> {
  const kept = { ...stored };
  if ('defaultReasoningEffort' in incoming) delete kept.customReasoningEffort;
  if (hasCustomEffort(incoming)) delete kept.defaultReasoningEffort;
  return kept;
}

/**
 * The effort a model uses when a chat and its agent choose none, read the way the query service reads it: a level in
 * `configuration`, then a custom effort, then a top-level level. Blank or unknown values aren't returned.
 */
export function storedModelEffort(config: Record<string, unknown>): {
  defaultReasoningEffort?: string;
  customReasoningEffort?: string;
} {
  const configuration = config.configuration as Configuration;
  const level = text(configuration?.defaultReasoningEffort);
  if (!level && hasCustomEffort(configuration)) {
    const custom = configuration?.customReasoningEffort;
    return customEffortProblem(text(custom))
      ? {}
      : { customReasoningEffort: text(custom) };
  }
  const applies = level || text(config.defaultReasoningEffort);
  return (REASONING_EFFORT_VALUES as readonly string[]).includes(applies)
    ? { defaultReasoningEffort: applies }
    : {};
}
