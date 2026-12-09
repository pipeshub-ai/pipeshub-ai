/**
 * A chat answer whose model ran out of time, found every slot busy, or could not be reached: each code is worded in
 * the reader's language with what to do, the CPU-mode forms point at a GPU deployment, and an answer cut off
 * mid-way keeps the text the model had shown, live and after a reload, with the notice under it.
 */
import React from 'react';
import { afterAll, afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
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
import { answerErrorText, isCutOffAnswer, nextActionKind, runErrorText } from '../harness-errors';
import { loadHistoricalMessages } from '../runtime';
import type { ConversationMessage } from '../types';
import { ChatResponse } from '../components/message-area/chat-response';
import { buildConversationMarkdown } from '../utils/export-conversation';

const CODES = [
  'model_timeout',
  'model_timeout_cpu',
  'answer_cut_off',
  'answer_cut_off_cpu',
  'model_busy',
  'model_busy_cpu',
  'model_unreachable',
] as const;
const LOCALES = ['cs-CZ', 'de-DE', 'en-IN', 'en-US', 'es-ES', 'hi-IN', 'ko-KR', 'zh-CN', 'zh-SG', 'zh-TW'];
const PARTIAL = 'The deploy failed because the migration';

beforeEach(() => installBrowserShims());
afterEach(() => cleanup());

describe('the words of a model that timed out, was busy or could not be reached', () => {
  const start = i18n.language;
  afterAll(async () => {
    await i18n.changeLanguage(start);
  });

  it('en-US: one clear sentence with a next step each; only the CPU forms name a GPU deployment', async () => {
    await i18n.changeLanguage('en-US');
    expect(answerErrorText('model_timeout')).toBe(
      'The AI model took too long to start answering. Try again, or ask a shorter question.',
    );
    expect(answerErrorText('model_timeout_cpu')).toBe(
      'The local AI model took too long to start answering. Try again or ask a shorter question. If this keeps happening, ask your admin about a GPU deployment.',
    );
    expect(answerErrorText('answer_cut_off')).toContain('this answer is cut off');
    expect(answerErrorText('model_busy')).toContain('busy answering other questions');
    expect(answerErrorText('model_unreachable')).toContain("couldn't connect to the AI model");
    for (const code of CODES) {
      expect(answerErrorText(code)?.includes('GPU'), code).toBe(code.endsWith('_cpu'));
    }
  });

  it.each(LOCALES)('%s: every code is worded, in that language, never as the key', async (locale) => {
    await i18n.changeLanguage(locale);
    for (const code of CODES) {
      const text = answerErrorText(code);
      expect(text, code).toBeTruthy();
      expect(text, code).not.toMatch(/chatStream\.|answerError/);
      expect(text?.includes('GPU'), `${locale} ${code}`).toBe(code.endsWith('_cpu'));
    }
    expect(runErrorText('AI_MODE_AGENTS_OFF')).not.toMatch(/chatStream\./);
  });

  it.each(LOCALES)('%s: the CPU mode card and the onboarding step say CPU is for evaluation and GPU for production', async (locale) => {
    await i18n.changeLanguage(locale);
    const cpu = i18n.t('workspace.aiModels.aiMode.modes.cpu.description');
    expect(cpu).toMatch(/GPU/);
    expect(cpu).not.toBe('Sized for servers without a GPU.');
    expect(i18n.t('onboarding.stepAiMode.intro')).toMatch(/CPU[\s\S]*GPU/);
    if (locale.startsWith('en')) {
      expect(cpu).toContain('proofs of concept');
      expect(cpu).toContain('use a GPU mode in production');
    }
  });

  it('offers Try again for a timeout or a cut-off answer, and waiting first when the model was busy or away', () => {
    expect(nextActionKind('answer', 'model_timeout_cpu')).toBe('retry');
    expect(nextActionKind('answer', 'answer_cut_off')).toBe('retry');
    expect(nextActionKind('answer', 'model_busy_cpu')).toBe('wait_then_retry');
    expect(nextActionKind('answer', 'model_unreachable')).toBe('wait_then_retry');
    expect(isCutOffAnswer('answer_cut_off_cpu')).toBe(true);
    expect(isCutOffAnswer('model_timeout')).toBe(false);
  });
});

describe('an answer the model stopped mid-way', () => {
  it('live: the final snapshot shows the partial answer with the notice under it, not the notice alone', async () => {
    await i18n.changeLanguage('en-US');
    const chunks: string[] = [];
    const callbacks = { onChunk: (c: { accumulated: string }) => chunks.push(c.accumulated) } as unknown as StreamMessageCallbacks;
    const handle = createAGUIEventHandler(callbacks);
    const snapshot = (errorCode: string, answer: string) =>
      handle({
        event: 'STATE_SNAPSHOT',
        data: { type: 'STATE_SNAPSHOT', snapshot: { final: true, answerMatchType: 'Error', errorCode, answer } },
      } as unknown as SSEEvent);

    snapshot('answer_cut_off_cpu', PARTIAL);
    snapshot('model_timeout', 'worker English');

    expect(chunks[0]).toBe(`${PARTIAL}\n\n${answerErrorText('answer_cut_off_cpu')}`);
    expect(chunks[1]).toBe(answerErrorText('model_timeout'));
  });

  it('after a reload: the saved row keeps the partial answer and is shown as the failure of its code', () => {
    const { messages } = loadHistoricalMessages([
      { _id: 'u1', messageType: 'user_query', content: 'Why did the deploy fail?', createdAt: '2026-12-06T10:00:00Z' },
      { _id: 'e1', messageType: 'error', content: PARTIAL, errorCode: 'answer_cut_off', createdAt: '2026-12-06T10:01:00Z' },
      { _id: 'u2', messageType: 'user_query', content: 'And now?', createdAt: '2026-12-06T10:02:00Z' },
      { _id: 'e2', messageType: 'error', content: 'worker English', errorCode: 'model_busy_cpu', createdAt: '2026-12-06T10:03:00Z' },
    ] as ConversationMessage[]);

    expect(messages[1]?.content).toEqual([{ type: 'text', text: PARTIAL }]);
    expect(messages[1]?.metadata?.custom?.streamError).toEqual({ code: 'answer_cut_off', source: 'answer' });
    expect(messages[3]?.content).toEqual([{ type: 'text', text: answerErrorText('model_busy_cpu') }]);
  });

  it('a cut-off answer with nothing shown reads as the notice alone', () => {
    const { messages } = loadHistoricalMessages([
      { _id: 'u1', messageType: 'user_query', content: 'q', createdAt: '2026-12-06T10:00:00Z' },
      { _id: 'e1', messageType: 'error', content: '', errorCode: 'answer_cut_off', createdAt: '2026-12-06T10:01:00Z' },
    ] as ConversationMessage[]);
    expect(messages[1]?.content).toEqual([{ type: 'text', text: answerErrorText('answer_cut_off') }]);
  });

  it('renders the partial answer, then the notice and Try again', async () => {
    await i18n.changeLanguage('en-US');
    renderInTheme(
      <ChatResponse
        question="Why did the deploy fail?"
        answer={PARTIAL}
        failed
        isLastMessage
        onRetry={vi.fn()}
        messageId="e1"
        streamError={{ code: 'answer_cut_off_cpu', source: 'answer' }}
      />,
    );
    expect(screen.getByTestId('answer-cut-off').textContent).toContain(PARTIAL);
    const card = screen.getByTestId('answer-failed');
    expect(card.textContent).toContain('this answer is cut off');
    expect(card.textContent).toContain('GPU deployment');
    expect(card.textContent).not.toContain(PARTIAL);
    expect(screen.getByTestId('answer-failed-retry')).toBeTruthy();
  });

  it('a timeout with no text renders the notice only', async () => {
    await i18n.changeLanguage('en-US');
    renderInTheme(
      <ChatResponse
        question="q"
        answer={answerErrorText('model_timeout') ?? ''}
        failed
        isLastMessage
        onRetry={vi.fn()}
        messageId="e1"
        streamError={{ code: 'model_timeout', source: 'answer' }}
      />,
    );
    expect(screen.queryByTestId('answer-cut-off')).toBeNull();
    expect(screen.getByTestId('answer-failed').textContent).toContain('took too long to start answering');
  });
});

describe('a refusal of a Private AI mode', () => {
  it.each(['AI_MODE_AGENTS_OFF', 'AI_MODE_PLACEMENT_REFUSED'])('%s offers no Try again: the same turn is refused again', async (code) => {
    await i18n.changeLanguage('en-US');
    renderInTheme(
      <ChatResponse
        question="q"
        answer={runErrorText(code) ?? ''}
        failed
        isLastMessage
        onRetry={vi.fn()}
        messageId="e1"
        streamError={{ code, source: 'run' }}
      />,
    );
    expect(screen.getByTestId('answer-failed').textContent).toContain(runErrorText(code) as string);
    expect(screen.queryByTestId('answer-failed-retry')).toBeNull();
  });

  it.each(LOCALES)('%s: AI_MODE_PLACEMENT_REFUSED is worded, never as the key', async (locale) => {
    await i18n.changeLanguage(locale);
    const text = runErrorText('AI_MODE_PLACEMENT_REFUSED');
    expect(text).toBeTruthy();
    expect(text).not.toMatch(/chatStream\./);
  });
});

describe('a cut-off answer outside the live chat', () => {
  const rows = [
    { _id: 'u', messageType: 'user_query', content: 'Why?', createdAt: '2026-12-06T10:00:00Z' },
    {
      _id: 'e',
      messageType: 'error',
      content: `${PARTIAL} [1]`,
      errorCode: 'answer_cut_off',
      citations: [{ citationId: 'c1', citationData: { _id: 'c1', content: 'migration log', chunkIndex: 1, citationType: 'vectordb|document', metadata: { recordName: 'Deploy log', recordId: 'r1' } } }],
      createdAt: '2026-12-06T10:01:00Z',
    },
  ] as unknown as ConversationMessage[];

  it('exports the partial answer with its notice, never as if it were complete', async () => {
    await i18n.changeLanguage('en-US');
    const { messages } = loadHistoricalMessages(rows);
    const md = buildConversationMarkdown('T', messages, { you: 'You', assistant: 'Assistant', sources: 'Sources' } as never);
    expect(md).toContain(PARTIAL);
    expect(md).toContain(`> ${answerErrorText('answer_cut_off')}`);
  });

  it('keeps the citations its partial text numbers after a reload', () => {
    const { messages } = loadHistoricalMessages(rows);
    const maps = messages[1]?.metadata?.custom?.citationMaps as { citationsOrder: Record<number, string> };
    expect(Object.keys(maps.citationsOrder).length).toBeGreaterThan(0);
  });

  it('live: the final frame keeps the citations of the partial text, and none for a notice-only failure', async () => {
    await i18n.changeLanguage('en-US');
    const seen: unknown[][] = [];
    const handle = createAGUIEventHandler({
      onChunk: (c: { citations: unknown[] }) => seen.push(c.citations),
    } as unknown as StreamMessageCallbacks);
    const cited = [{ citationId: 'c1', content: 'migration log' }];
    const frame = (errorCode: string) =>
      handle({
        event: 'STATE_SNAPSHOT',
        data: { type: 'STATE_SNAPSHOT', snapshot: { final: true, answerMatchType: 'Error', errorCode, answer: `${PARTIAL} [1]`, citations: cited } },
      } as unknown as SSEEvent);
    frame('answer_cut_off');
    frame('model_timeout');
    expect(seen[0]).toEqual(cited);
    expect(seen[1]).toEqual([]);
  });
});
