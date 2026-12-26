/**
 * A failed answer, for every typed error the chat can show (admission, run and answer codes): the failure card's own Try again and the page's one-click next
 * step are never both offered; a step that is not a retry (New chat, Reload) replaces the card's retry, and with it the actions that would send the same turn
 * again (Regenerate, Edit), which the server refuses. A retry kind keeps the card's Try again and the actions.
 */
import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, screen } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';
import { installBrowserShims, renderInTheme } from '@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness';

vi.mock('next/navigation', () => ({ useRouter: () => ({ push: vi.fn() }) }));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/lib/hooks/use-is-mobile', () => ({ useIsMobile: () => false }));
vi.mock('@/app/(main)/workspace/mcp-servers/api', () => ({ McpServersApi: {} }));
vi.mock('../../../streaming', () => ({ streamMessageForSlot: vi.fn() }));

import { ChatResponse } from '../chat-response';
import { NEXT_ACTION_TABLES, oneClickStep, type ErrorSource } from '../../../harness-errors';
import { ERROR_CODES } from '@/lib/contracts/harness/generated/ext/pipeshub/errors';
import { approvalAskRules, runErrorExtras } from '@/config';
import { answerOffers } from './answer-actions';

beforeEach(() => installBrowserShims());
afterEach(() => cleanup());

const CASES: Array<[ErrorSource, string]> = [
  ...Object.keys(ERROR_CODES).map((k) => ['admission', `HTTP_AGENT_HARNESS_${k}`] as [ErrorSource, string]),
  ...Object.keys(NEXT_ACTION_TABLES.runErrors).map((k) => ['run', k] as [ErrorSource, string]),
  ...Object.keys(runErrorExtras).map((k) => ['run', k] as [ErrorSource, string]),
  ...Object.keys(NEXT_ACTION_TABLES.answerErrors).map((k) => ['answer', k] as [ErrorSource, string]),
  ...Object.keys(approvalAskRules.answerErrors).map((k) => ['answer', k] as [ErrorSource, string]),
];
const NOT_A_RETRY = CASES.filter(([source, code]) => ['new_conversation', 'reload'].includes(oneClickStep(source, code) ?? ''));

const show = (source: ErrorSource, code: string, isLastMessage: boolean) =>
  renderInTheme(
    <ChatResponse question="Q" answer="words" failed isLastMessage={isLastMessage} onRetry={vi.fn()} messageId="m1" streamError={{ code, source }} />,
  );
const actionNames = (root: HTMLElement) => Array.from(root.querySelectorAll('button')).map((b) => (b.getAttribute('aria-label') ?? b.textContent ?? '').trim());

describe('the table of typed errors is covered', () => {
  it('has codes whose step is not a retry', () => {
    expect(NOT_A_RETRY.length).toBeGreaterThan(0);
  });
});

describe.each([true, false])('a failed answer, last reply: %s', (last) => {
  it.each(CASES)('%s %s never offers the card\'s retry and a next step together', (source, code) => {
    show(source, code, last);
    const retry = screen.queryAllByTestId('answer-failed-retry').length;
    const step = screen.queryAllByTestId('error-next-step').length;
    expect(retry + step).toBeLessThanOrEqual(1);
    if (!NOT_A_RETRY.some(([s, c]) => s === source && c === code)) expect(step).toBe(0);
  });

  it.each(NOT_A_RETRY)('%s %s: no card retry, no Regenerate, no Edit; the step only on the newest reply', (source, code) => {
    const { container } = show(source, code, last);
    expect(screen.queryByTestId('answer-failed-retry')).toBeNull();
    expect(screen.queryAllByTestId('error-next-step').length).toBe(last ? 1 : 0);
    expect(actionNames(container).join('|')).not.toMatch(/\bEdit\b/);
    // Regenerate sits behind ⋯ with the answer's other actions.
    expect(answerOffers('Regenerate')).toBe(false);
  });
});

describe('a retryable failed answer keeps its Try again and its actions', () => {
  it('ACCESS_POLICY_UNAVAILABLE on the newest reply', () => {
    show('admission', 'HTTP_AGENT_HARNESS_ACCESS_POLICY_UNAVAILABLE', true);
    expect(screen.getByTestId('answer-failed-retry').textContent).toContain('Try again');
    expect(answerOffers('Regenerate')).toBe(true);
  });
});
