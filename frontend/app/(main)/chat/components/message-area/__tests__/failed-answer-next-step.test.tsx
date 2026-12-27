/**
 * WP-18 (UX-06) on a failed answer: the failure card keeps its own "Try again" for a retry, and a typed error whose next step is not a retry
 * (the conversation was deleted: New chat; reload) offers that step under the card instead of a Try again that would be refused again.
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

beforeEach(() => installBrowserShims());
afterEach(() => cleanup());

const show = (code: string, source: 'admission' | 'run' = 'admission', isLastMessage = true) =>
  renderInTheme(<ChatResponse question="Q" answer="words" failed isLastMessage={isLastMessage} onRetry={vi.fn()} streamError={{ code, source }} />);

describe('a failed answer and the next step of its typed error', () => {
  it('a retryable error (the org rules cannot be read) keeps the card\'s Try again and adds no second button', () => {
    show('HTTP_AGENT_HARNESS_ACCESS_POLICY_UNAVAILABLE');
    expect(screen.getByTestId('answer-failed-retry').textContent).toBe('Try again');
    expect(screen.queryByTestId('error-next-step')).toBeNull();
  });

  it('a deleted conversation offers New chat, and no Try again that would be refused again', () => {
    show('HTTP_AGENT_HARNESS_SESSION_ERASED');
    const step = screen.getByTestId('error-next-step');
    expect(step.getAttribute('data-step')).toBe('new_conversation');
    expect(step.textContent).toContain('New chat');
    expect(screen.queryByTestId('answer-failed-retry')).toBeNull();
  });

  it('only the newest reply offers the step', () => {
    show('HTTP_AGENT_HARNESS_SESSION_ERASED', 'admission', false);
    expect(screen.queryByTestId('error-next-step')).toBeNull();
  });
});
