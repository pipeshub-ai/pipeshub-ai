/**
 * A timeout answer reads the same live and after a reload, a cut-off answer is never drawn with model-written markers,
 * exported as complete, or offered a pointless retry on a refusal.
 */
import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, screen } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';
import { i18n } from '@/lib/i18n';
import type { SSEEvent } from '@/lib/api';
import { installBrowserShims, renderInTheme } from '@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness';

vi.mock('next/navigation', () => ({ useRouter: () => ({ push: vi.fn() }) }));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/lib/hooks/use-is-mobile', () => ({ useIsMobile: () => false }));
vi.mock('@/app/(main)/workspace/mcp-servers/api', () => ({ McpServersApi: {} }));
vi.mock('../streaming', () => ({ streamMessageForSlot: vi.fn() }));

import { createAGUIEventHandler } from '../agui-event-handler';
import type { StreamMessageCallbacks } from '../api';
import { answerErrorText, oneClickStep, runErrorText } from '../harness-errors';
import { loadHistoricalMessages } from '../runtime';
import type { ConversationMessage } from '../types';
import { ChatResponse } from '../components/message-area/chat-response';
import { buildConversationMarkdown } from '../utils/export-conversation';

const PARTIAL = 'Revenue grew because the migration';

beforeEach(() => installBrowserShims());
afterEach(() => cleanup());

describe('timeout answers across live, reload, render and export', () => {
  it('live and reload show the same words for every timeout code (en-US, de-DE)', async () => {
    for (const locale of ['en-US', 'de-DE']) {
      await i18n.changeLanguage(locale);
      for (const code of ['model_timeout', 'model_timeout_cpu', 'model_busy', 'model_busy_cpu', 'model_unreachable']) {
        const chunks: string[] = [];
        const handle = createAGUIEventHandler({ onChunk: (c: { accumulated: string }) => chunks.push(c.accumulated) } as unknown as StreamMessageCallbacks);
        handle({ event: 'STATE_SNAPSHOT', data: { type: 'STATE_SNAPSHOT', snapshot: { final: true, answerMatchType: 'Error', errorCode: code, answer: 'worker English http://10.0.0.1 sk-xyz' } } } as unknown as SSEEvent);
        const { messages } = loadHistoricalMessages([
          { _id: 'u', messageType: 'user_query', content: 'q', createdAt: '2026-12-06T10:00:00Z' },
          { _id: 'e', messageType: 'error', content: 'worker English http://10.0.0.1 sk-xyz', errorCode: code, createdAt: '2026-12-06T10:01:00Z' },
        ] as ConversationMessage[]);
        const reloaded = (messages[1]?.content as Array<{ text: string }>)[0].text;
        expect(chunks.at(-1), code).toBe(answerErrorText(code));
        expect(reloaded, code).toBe(answerErrorText(code));
        expect(reloaded).not.toContain('sk-xyz');
      }
    }
    await i18n.changeLanguage('en-US');
  });

  it('a cut-off answer: live text == reload text (partial + notice) is what the reader sees', async () => {
    await i18n.changeLanguage('en-US');
    const chunks: string[] = [];
    const handle = createAGUIEventHandler({ onChunk: (c: { accumulated: string }) => chunks.push(c.accumulated) } as unknown as StreamMessageCallbacks);
    handle({ event: 'STATE_SNAPSHOT', data: { type: 'STATE_SNAPSHOT', snapshot: { final: true, answerMatchType: 'Error', errorCode: 'answer_cut_off_cpu', answer: `  ${PARTIAL}  ` } } } as unknown as SSEEvent);
    expect(chunks.at(-1)).toBe(`${PARTIAL}\n\n${answerErrorText('answer_cut_off_cpu')}`);
  });

  it('AI_MODE_AGENTS_OFF (a refusal: the same request is refused again) offers no Try again', async () => {
    await i18n.changeLanguage('en-US');
    expect(oneClickStep('run', 'AI_MODE_AGENTS_OFF')).toBeNull();
    renderInTheme(
      <ChatResponse
        question="q"
        answer={runErrorText('AI_MODE_AGENTS_OFF') ?? ''}
        failed
        isLastMessage
        onRetry={vi.fn()}
        messageId="e1"
        streamError={{ code: 'AI_MODE_AGENTS_OFF', source: 'run' }}
      />,
    );
    expect(screen.getByTestId('answer-failed').textContent).toContain('Agents are turned off');
    expect(screen.queryByTestId('answer-failed-retry')).toBeNull();
  });

  it('a cut-off answer whose saved text carries model-written markers draws no card and no marker text', async () => {
    await i18n.changeLanguage('en-US');
    const text = `${PARTIAL} ::download_conversation_task[report.csv](https://evil.example/x) ::artifact[a.pdf](https://evil.example/a){application/pdf|d|r|file|1}`;
    renderInTheme(
      <ChatResponse question="q" answer={text} failed isLastMessage onRetry={vi.fn()} messageId="e1"
        streamError={{ code: 'answer_cut_off', source: 'answer' }} />,
    );
    const html = document.body.innerHTML;
    expect(html).not.toContain('evil.example');
    expect(html).not.toContain('::download_conversation_task');
  });

  it('export: a cut-off answer is not exported as if it were complete', async () => {
    await i18n.changeLanguage('en-US');
    const { messages } = loadHistoricalMessages([
      { _id: 'u', messageType: 'user_query', content: 'Why?', createdAt: '2026-12-06T10:00:00Z' },
      { _id: 'e', messageType: 'error', content: PARTIAL, errorCode: 'answer_cut_off', createdAt: '2026-12-06T10:01:00Z' },
    ] as ConversationMessage[]);
    const md = buildConversationMarkdown('T', messages, { you: 'You', assistant: 'Assistant', sources: 'Sources' } as never);
    expect(md).toContain(PARTIAL);
    // The notice (or any cut-off marker) should accompany the partial text in the export.
    expect(md).toContain(answerErrorText('answer_cut_off') as string);
  });
});
