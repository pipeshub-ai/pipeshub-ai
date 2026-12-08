'use client';

import React from 'react';
import { Callout, Flex, Text, TextField } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';

/** The most the server accepts for either key (`configuration.rateLimit`). */
export const RATE_LIMIT_MAX = 1_000_000_000;
/** Below these a limit is allowed but makes every large chunk slow. */
export const LOW_REQUESTS_PER_MINUTE = 60;
export const LOW_TOKENS_PER_MINUTE = 10_000;
/** PipesHub aims at this share of the limit, and one request takes at most this many seconds of it. */
const TARGET_SHARE = 0.85;
const REQUEST_SECONDS_OF_RATE = 9;

/** What the two inputs hold: text, so a half-typed number is not rewritten under the cursor. */
export interface RateLimitDraft {
  requestsPerMinute: string;
  tokensPerMinute: string;
}

export const EMPTY_RATE_LIMIT_DRAFT: RateLimitDraft = { requestsPerMinute: '', tokensPerMinute: '' };

const KEYS = ['requestsPerMinute', 'tokensPerMinute'] as const;

function wholeLimit(value: unknown): number | null {
  return typeof value === 'number' && Number.isInteger(value) && value >= 1 && value <= RATE_LIMIT_MAX
    ? value
    : null;
}

/** The stored `rateLimit` as input text. A value the server would not accept shows as empty. */
export function rateLimitDraftFrom(stored: unknown): RateLimitDraft {
  if (!stored || typeof stored !== 'object' || Array.isArray(stored)) return EMPTY_RATE_LIMIT_DRAFT;
  const source = stored as Record<string, unknown>;
  const text = (key: (typeof KEYS)[number]) => {
    const value = wholeLimit(source[key]);
    return value === null ? '' : String(value);
  };
  return { requestsPerMinute: text('requestsPerMinute'), tokensPerMinute: text('tokensPerMinute') };
}

/** An empty input is fine (no limit); anything else must be a whole number the server accepts. */
function parseInput(text: string): { ok: boolean; value: number | null } {
  const trimmed = text.trim();
  if (trimmed === '') return { ok: true, value: null };
  if (!/^\d+$/.test(trimmed)) return { ok: false, value: null };
  const value = Number(trimmed);
  return value >= 1 && value <= RATE_LIMIT_MAX ? { ok: true, value } : { ok: false, value: null };
}

export function rateLimitDraftIsValid(draft: RateLimitDraft): boolean {
  return KEYS.every((key) => parseInput(draft[key]).ok);
}

/** What to send: both keys, or `null` when both are empty (which clears the limit). */
export function rateLimitPayload(
  draft: RateLimitDraft,
): { requestsPerMinute: number | null; tokensPerMinute: number | null } | null {
  const requestsPerMinute = parseInput(draft.requestsPerMinute).value;
  const tokensPerMinute = parseInput(draft.tokensPerMinute).value;
  return requestsPerMinute === null && tokensPerMinute === null ? null : { requestsPerMinute, tokensPerMinute };
}

/** The largest chunk, in tokens, that one request may carry at this TPM (9 seconds of the 85% target). */
export function largestChunkTokens(tokensPerMinute: number): number {
  return Math.floor((tokensPerMinute * TARGET_SHARE * REQUEST_SECONDS_OF_RATE) / 60);
}

interface RateLimitFieldsProps {
  value: RateLimitDraft;
  onChange: (next: RateLimitDraft) => void;
  disabled?: boolean;
}

/**
 * The provider's own limits for an embedding model, as its dashboard shows them. Both are optional;
 * with neither set, PipesHub does not pace this model.
 */
export function RateLimitFields({ value, onChange, disabled }: RateLimitFieldsProps) {
  const { t, i18n } = useTranslation();
  const format = (n: number) => new Intl.NumberFormat(i18n.language).format(n);
  const requests = parseInput(value.requestsPerMinute);
  const tokens = parseInput(value.tokensPerMinute);
  const lowRequests = requests.ok && requests.value !== null && requests.value < LOW_REQUESTS_PER_MINUTE;
  const lowTokens = tokens.ok && tokens.value !== null && tokens.value < LOW_TOKENS_PER_MINUTE;

  const input = (key: (typeof KEYS)[number], label: string, parsed: { ok: boolean }) => (
    <Flex direction="column" gap="1" style={{ flex: 1, minWidth: 0 }}>
      <Text as="label" size="2" weight="medium" htmlFor={`rate-limit-${key}`} style={{ color: 'var(--slate-12)' }}>
        {label}
      </Text>
      <TextField.Root
        id={`rate-limit-${key}`}
        inputMode="numeric"
        value={value[key]}
        disabled={disabled}
        color={parsed.ok ? undefined : 'red'}
        aria-invalid={!parsed.ok}
        placeholder={t('workspace.aiModels.rateLimitPlaceholder')}
        onChange={(event) => onChange({ ...value, [key]: event.target.value })}
      />
    </Flex>
  );

  return (
    <Flex direction="column" gap="2" data-testid="ai-model-rate-limit">
      <Text size="2" weight="medium" style={{ color: 'var(--slate-12)' }}>
        {t('workspace.aiModels.rateLimitTitle')}
      </Text>
      <Text size="1" style={{ color: 'var(--gray-11)' }}>
        {t('workspace.aiModels.rateLimitHelp')}
      </Text>
      <Flex gap="3" direction={{ initial: 'column', sm: 'row' }}>
        {input('requestsPerMinute', t('workspace.aiModels.rateLimitRpmLabel'), requests)}
        {input('tokensPerMinute', t('workspace.aiModels.rateLimitTpmLabel'), tokens)}
      </Flex>
      {!requests.ok || !tokens.ok ? (
        <Text size="1" role="alert" style={{ color: 'var(--red-11)' }}>
          {t('workspace.aiModels.rateLimitInvalid', { max: format(RATE_LIMIT_MAX) })}
        </Text>
      ) : null}
      {lowRequests || lowTokens ? (
        <Callout.Root color="amber" size="1" variant="surface" role="status" data-testid="ai-model-rate-limit-warning">
          <Callout.Icon>
            <MaterialIcon name="warning" size={16} />
          </Callout.Icon>
          <Callout.Text>
            {lowRequests ? (
              <>{t('workspace.aiModels.rateLimitLowRpm', { floor: LOW_REQUESTS_PER_MINUTE })} </>
            ) : null}
            {lowTokens && tokens.value !== null
              ? t('workspace.aiModels.rateLimitLowTpm', {
                  floor: format(LOW_TOKENS_PER_MINUTE),
                  chunk: format(largestChunkTokens(tokens.value)),
                })
              : null}
          </Callout.Text>
        </Callout.Root>
      ) : null}
    </Flex>
  );
}
