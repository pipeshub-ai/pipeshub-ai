/**
 * A reply to a question card also names its choices by option id.
 *
 * The `User selections:` text is what the person reads and what a server that does not know the field answers from.
 * Two options can read the same ("Report") and still be different records, so the request also carries `answers`:
 * one item per question in that text, with the card's own question uuid and the ids of the options picked.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { AskUserQuestionAnswer, AskUserQuestionPayload, StreamChatRequest } from '../types';

vi.mock('@/lib/store/auth-store', () => ({
  useAuthStore: { getState: () => ({ isHydrated: true }) },
  hydrateAuthStore: vi.fn(),
  LOGIN_NAVIGATION_EVENT: 'pipeshub:request-login-navigation',
}));

vi.mock('@/lib/api', () => ({
  apiClient: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
  streamSSERequest: vi.fn(),
  streamSSEGet: vi.fn(),
}));

vi.mock('../utils/client-time', () => ({
  getClientTimezone: () => 'Asia/Kolkata',
  getClientCurrentTime: () => '2026-10-12T10:00:00+05:30',
}));

const streamMessageForSlot = vi.fn();
vi.mock('../streaming', () => ({
  streamMessageForSlot: (...args: unknown[]) => streamMessageForSlot(...args),
  cancelStreamForSlot: vi.fn(),
}));

const { streamSSERequest } = await import('@/lib/api');
const { ChatApi } = await import('../api');
const { useChatStore } = await import('../store');
const { answerQuestionCard } = await import('../question-answer');
const { buildAnswerMessage, buildCardAnswers, buildResumeMessage } = await import(
  '../components/message-area/ask-user-question-card'
);

const MODEL = { modelKey: 'model-1', modelName: 'gpt-5', modelFriendlyName: 'GPT-5' };
const initialSettings = useChatStore.getState().settings;

const SOMETHING_ELSE = '__something_else__';
const NO_PREFERENCE = '__no_preference__';

type Option = { id: string; label: string; isUserInput?: boolean };
const ask = (uuid: string, question: string, options: Option[], multiSelect = false) => ({
  uuid,
  question,
  multiSelect,
  options: options.map((o) => ({ isUserInput: false, ...o })),
});
const card = (...questions: ReturnType<typeof ask>[]): AskUserQuestionPayload => ({ name: 'ask_user_question', questions });
const pick = (uuid: string, ids: string[], userInputs: Record<string, string> = {}): AskUserQuestionAnswer => ({
  questionUuid: uuid,
  selectedOptionIds: ids,
  userInputs,
});

// Two options that read the same and are two different records.
const which = ask('q-which', 'Which one should I use?', [
  { id: 'rec-a', label: 'Report' },
  { id: 'rec-b', label: 'Report' },
  { id: 'rec-c', label: 'Summary' },
]);
const format = ask('q-format', 'Which format?', [
  { id: 'fmt-table', label: 'Table' },
  { id: 'fmt-chart', label: 'Chart' },
  { id: 'fmt-other', label: 'Another format', isUserInput: true },
]);
const topics = ask('q-topics', 'What should I analyze?', [
  { id: 't-1', label: 'Totals' },
  { id: 't-2', label: 'Trends' },
], true);

function openCard(payload: AskUserQuestionPayload, extra: Record<string, unknown> = {}): string {
  const slotId = useChatStore.getState().createSlot(null);
  useChatStore.getState().setDefaultModelForCtx('assistant', MODEL);
  useChatStore.getState().updateSlot(slotId, {
    pendingAskUserQuestion: { assistantMessageId: 'row-1', payload, answers: {}, status: 'pending', ...extra },
  });
  return slotId;
}

/** The request `answerQuestionCard` hands to the stream. */
async function sentRequest(slotId: string, text: string, answers: Record<string, AskUserQuestionAnswer>) {
  await answerQuestionCard(slotId, text, answers);
  expect(streamMessageForSlot).toHaveBeenCalledTimes(1);
  const [, sentText, request] = streamMessageForSlot.mock.calls[0] as [string, string, StreamChatRequest];
  return { sentText, request };
}

beforeEach(() => {
  streamMessageForSlot.mockReset();
  streamMessageForSlot.mockResolvedValue(undefined);
  vi.mocked(streamSSERequest).mockReset();
  useChatStore.setState({
    slots: {},
    activeSlotId: null,
    settings: { ...initialSettings, selectedModels: {}, defaultModels: {}, availableModels: {} },
  });
});

describe('the choices a card reply names by id', () => {
  it('names each answered question by its uuid, with the ids picked', () => {
    const payload = card(which, format);
    const answers = { 'q-which': pick('q-which', ['rec-b']), 'q-format': pick('q-format', ['fmt-chart']) };
    expect(buildCardAnswers(payload, answers, buildAnswerMessage(payload, answers))).toEqual([
      { questionUuid: 'q-which', optionIds: ['rec-b'] },
      { questionUuid: 'q-format', optionIds: ['fmt-chart'] },
    ]);
  });

  it('tells two options that read the same apart by their ids', () => {
    const payload = card(which);
    const first = { 'q-which': pick('q-which', ['rec-a']) };
    const second = { 'q-which': pick('q-which', ['rec-b']) };
    // The text a person reads is the same for both ...
    expect(buildAnswerMessage(payload, first)).toBe(buildAnswerMessage(payload, second));
    // ... the ids are not.
    expect(buildCardAnswers(payload, first, buildAnswerMessage(payload, first))).toEqual([{ questionUuid: 'q-which', optionIds: ['rec-a'] }]);
    expect(buildCardAnswers(payload, second, buildAnswerMessage(payload, second))).toEqual([{ questionUuid: 'q-which', optionIds: ['rec-b'] }]);
  });

  it('carries the words typed for an option that takes them, and for something else', () => {
    const payload = card(format, topics);
    const answers = {
      'q-format': pick('q-format', ['fmt-other'], { 'fmt-other': '  A slide deck ' }),
      'q-topics': pick('q-topics', ['t-1', SOMETHING_ELSE], { [SOMETHING_ELSE]: 'Churn' }),
    };
    expect(buildCardAnswers(payload, answers, buildAnswerMessage(payload, answers))).toEqual([
      { questionUuid: 'q-format', optionIds: ['fmt-other'], text: 'A slide deck' },
      { questionUuid: 'q-topics', optionIds: ['t-1', SOMETHING_ELSE], text: 'Churn' },
    ]);
  });

  it('names nothing when one question has two typed choices: its text keeps both', () => {
    const multi = ask('q-m', 'Which outputs?', [{ id: 'm-own', label: 'Your own', isUserInput: true }, { id: 'm-1', label: 'Chart' }], true);
    const payload = card(multi);
    const answers = { 'q-m': pick('q-m', ['m-own', SOMETHING_ELSE], { 'm-own': 'CSV', [SOMETHING_ELSE]: 'Include totals' }) };
    expect(buildCardAnswers(payload, answers, buildAnswerMessage(payload, answers))).toEqual([]);
  });

  it('carries the card\'s own "no preference" id', () => {
    const payload = card(which);
    const answers = { 'q-which': pick('q-which', [NO_PREFERENCE]) };
    expect(buildCardAnswers(payload, answers, buildAnswerMessage(payload, answers))).toEqual([
      { questionUuid: 'q-which', optionIds: [NO_PREFERENCE] },
    ]);
  });

  it('names only the questions in the text: a resume sends only what is new or changed', () => {
    const payload = card(which, format, topics);
    const sent = { 'q-which': pick('q-which', ['rec-a']), 'q-format': pick('q-format', ['fmt-table']) };
    const answers = {
      ...sent,
      'q-format': pick('q-format', ['fmt-chart']), // changed
      'q-topics': pick('q-topics', ['t-1', 't-2']), // new
    };
    const text = buildResumeMessage(payload, answers, sent);
    expect(text).not.toContain('Which one should I use?');
    expect(buildCardAnswers(payload, answers, text, sent)).toEqual([
      { questionUuid: 'q-format', optionIds: ['fmt-chart'] },
      { questionUuid: 'q-topics', optionIds: ['t-1', 't-2'] },
    ]);
  });

  it('names the question the text answers, when two questions read the same', () => {
    const first = ask('q-1', 'Which one should I use?', [{ id: 'a', label: 'Report A' }, { id: 'b', label: 'Report B' }]);
    const second = ask('q-2', 'Which one should I use?', [{ id: 'x', label: 'Summary X' }, { id: 'y', label: 'Summary Y' }]);
    const payload = card(first, second);
    const sent = { 'q-1': pick('q-1', ['a']), 'q-2': pick('q-2', ['x']) };
    const answers = { ...sent, 'q-2': pick('q-2', ['y']) };
    const text = buildResumeMessage(payload, answers, sent);
    expect(text).toBe('User selections:\n1. "Which one should I use?" → Summary Y');
    expect(buildCardAnswers(payload, answers, text, sent)).toEqual([{ questionUuid: 'q-2', optionIds: ['y'] }]);
  });

  it('names nothing when the text is not the reply these answers make', () => {
    const payload = card(which, format);
    const sent = { 'q-which': pick('q-which', ['rec-a']), 'q-format': pick('q-format', ['fmt-table']) };
    const answers = { ...sent, 'q-format': pick('q-format', ['fmt-chart']) };
    expect(buildCardAnswers(payload, answers, buildResumeMessage(payload, answers, sent))).toEqual([]);
  });

  it('names nothing when one answered question cannot be named: the server would read only the ids', () => {
    const multi = ask('q-multi', 'Which sources?', [
      { id: 's-1', label: 'Mail' },
      { id: 's-other', label: 'Another source', isUserInput: true },
    ], true);
    const payload = card(which, multi);
    const answers = {
      'q-which': pick('q-which', ['rec-a']),
      'q-multi': pick('q-multi', ['s-other', SOMETHING_ELSE], { 's-other': 'x'.repeat(1000), [SOMETHING_ELSE]: 'y'.repeat(1000) }),
    };
    expect(buildCardAnswers(payload, answers, buildAnswerMessage(payload, answers))).toEqual([]);
  });

  it('names nothing when an answered question has no uuid, and leaves out one with no answer', () => {
    const payload = card(which, { ...format, uuid: undefined } as unknown as ReturnType<typeof ask>);
    const answers = { 'q-which': pick('q-which', ['rec-a']) };
    expect(buildCardAnswers(payload, answers, buildAnswerMessage(payload, answers))).toEqual([
      { questionUuid: 'q-which', optionIds: ['rec-a'] },
    ]);
    const both = { ...answers, 'q-format': pick('q-format', ['fmt-chart']) };
    expect(buildCardAnswers(payload, both, buildAnswerMessage(payload, both))).toEqual([]);
  });

  it('names nothing when a pick is not one of the card\'s options', () => {
    const payload = card(which, format);
    const answers = { 'q-which': pick('q-which', ['not-an-option']), 'q-format': pick('q-format', ['fmt-table']) };
    expect(buildCardAnswers(payload, answers, buildAnswerMessage(payload, answers))).toEqual([]);
  });

  it('names nothing for text that is not a card reply', () => {
    const payload = card(which);
    const answers = { 'q-which': pick('q-which', ['rec-a']) };
    expect(buildCardAnswers(payload, answers, 'Please use the first report')).toEqual([]);
    expect(buildCardAnswers(payload, {}, 'User selections:\n1. "Which one should I use?" → ')).toEqual([]);
  });

  it('keeps to what the server takes: 12 questions, 8 ids, typed words up to 2000 characters', () => {
    const many = Array.from({ length: 14 }, (_, i) => ask(`q-${i}`, `Question ${i}?`, [{ id: `o-${i}`, label: 'Yes' }]));
    const payload = card(...many);
    const answers = Object.fromEntries(many.map((q, i) => [q.uuid, pick(q.uuid, [`o-${i}`])]));
    expect(buildCardAnswers(payload, answers, buildAnswerMessage(payload, answers))).toEqual([]);
    const twelve = card(...many.slice(0, 12));
    expect(buildCardAnswers(twelve, answers, buildAnswerMessage(twelve, answers))).toHaveLength(12);

    const wide = ask('q-wide', 'Which of these?', Array.from({ length: 9 }, (_, i) => ({ id: `w-${i}`, label: `W${i}` })), true);
    const wideAnswers = { 'q-wide': pick('q-wide', Array.from({ length: 9 }, (_, i) => `w-${i}`)) };
    expect(buildCardAnswers(card(wide), wideAnswers, buildAnswerMessage(card(wide), wideAnswers))).toEqual([]);

    const typed = { 'q-format': pick('q-format', ['fmt-other'], { 'fmt-other': 'x'.repeat(2001) }) };
    expect(buildCardAnswers(card(format), typed, buildAnswerMessage(card(format), typed))).toEqual([]);
  });
});

describe('the request a card reply sends', () => {
  it('carries the answers beside the text, and the text is as it always was', async () => {
    const payload = card(which, format);
    const slotId = openCard(payload);
    const answers = { 'q-which': pick('q-which', ['rec-b']), 'q-format': pick('q-format', ['fmt-table']) };
    const text = buildAnswerMessage(payload, answers);

    const { sentText, request } = await sentRequest(slotId, text, answers);

    // Golden: the text is byte-identical to what was sent before the field existed.
    expect(sentText).toBe('User selections:\n1. "Which one should I use?" → Report\n2. "Which format?" → Table');
    expect(request.query).toBe(sentText);
    expect(request.answers).toEqual([
      { questionUuid: 'q-which', optionIds: ['rec-b'] },
      { questionUuid: 'q-format', optionIds: ['fmt-table'] },
    ]);
  });

  it('gives two same-labelled picks the same text and different ids', async () => {
    const payload = card(which);
    const a = await sentRequest(openCard(payload), buildAnswerMessage(payload, { 'q-which': pick('q-which', ['rec-a']) }), {
      'q-which': pick('q-which', ['rec-a']),
    });
    streamMessageForSlot.mockClear();
    const b = await sentRequest(openCard(payload), buildAnswerMessage(payload, { 'q-which': pick('q-which', ['rec-b']) }), {
      'q-which': pick('q-which', ['rec-b']),
    });
    expect(a.sentText).toBe(b.sentText);
    expect(a.request.answers).toEqual([{ questionUuid: 'q-which', optionIds: ['rec-a'] }]);
    expect(b.request.answers).toEqual([{ questionUuid: 'q-which', optionIds: ['rec-b'] }]);
  });

  it('sends only the changed question after a partial resume, with its text', async () => {
    const payload = card(which, format);
    const sent = { 'q-which': pick('q-which', ['rec-a']), 'q-format': pick('q-format', ['fmt-table']) };
    const slotId = openCard(payload, { sentAnswers: sent });
    const answers = { ...sent, 'q-format': pick('q-format', ['fmt-other'], { 'fmt-other': 'A slide deck' }) };
    const text = buildResumeMessage(payload, answers, sent);

    const { sentText, request } = await sentRequest(slotId, text, answers);

    expect(sentText).toBe('User selections:\n1. "Which format?" → A slide deck');
    expect(request.answers).toEqual([{ questionUuid: 'q-format', optionIds: ['fmt-other'], text: 'A slide deck' }]);
  });

  it('sends no answers on a message that is not a card reply', async () => {
    const { buildStreamChatRequestForSlot } = await import('../runtime');
    const slotId = openCard(card(which));
    const request = buildStreamChatRequestForSlot(slotId, 'Please use the first report');
    expect(request).not.toHaveProperty('answers');
    expect(request?.query).toBe('Please use the first report');
  });

  it('a new choice that reads like the refused one is a new turn; the same choice again keeps its turn', async () => {
    const payload = card(which);
    const slotId = openCard(payload);
    const runIds: string[] = [];
    streamMessageForSlot.mockImplementation((...args: unknown[]) => {
      const options = args[3] as { runId: string; onSendOutcome: (o: unknown) => void };
      runIds.push(options.runId);
      options.onSendOutcome({ failed: { retry: false, code: 'REFUSED' } });
      return Promise.resolve();
    });
    const send = (id: string) => {
      const answers = { 'q-which': pick('q-which', [id]) };
      return answerQuestionCard(slotId, buildAnswerMessage(payload, answers), answers);
    };
    await send('rec-a');
    await send('rec-b');
    await send('rec-b');
    expect(runIds).toHaveLength(3);
    expect(runIds[1]).not.toBe(runIds[0]);
    expect(runIds[2]).toBe(runIds[1]);
  });

  it('sends no answers when no choice can be named', async () => {
    const payload = card(which);
    const slotId = openCard(payload);
    const answers = { 'q-which': pick('q-which', ['not-an-option']) };
    const { request } = await sentRequest(slotId, buildAnswerMessage(payload, answers), answers);
    expect(request).not.toHaveProperty('answers');
  });
});

describe('the body that goes to the server', () => {
  const REQUEST: StreamChatRequest = {
    query: 'User selections:\n1. "Which one should I use?" → Report',
    ...MODEL,
    chatMode: 'internal_search',
    filters: { apps: [], kb: [] },
    runId: '3f1c2a8e-9d0b-4c5e-8a7f-112233445566',
    conversationId: 'c-1',
    answers: [{ questionUuid: 'q-which', optionIds: ['rec-b'] }],
  };

  async function bodyOf(request: StreamChatRequest): Promise<Record<string, unknown>> {
    vi.mocked(streamSSERequest).mockResolvedValue(undefined as never);
    await ChatApi.streamMessage(request, {});
    expect(streamSSERequest).toHaveBeenCalledTimes(1);
    return vi.mocked(streamSSERequest).mock.calls[0][1] as Record<string, unknown>;
  }

  it('an assistant chat carries answers next to the text', async () => {
    const body = await bodyOf(REQUEST);
    expect(body.query).toBe(REQUEST.query);
    expect(body.answers).toEqual([{ questionUuid: 'q-which', optionIds: ['rec-b'] }]);
  });

  it('an agent chat carries answers next to the text', async () => {
    const body = await bodyOf({ ...REQUEST, agentId: 'agent-1', chatMode: 'agent:auto' });
    expect(body.query).toBe(REQUEST.query);
    expect(body.answers).toEqual([{ questionUuid: 'q-which', optionIds: ['rec-b'] }]);
  });

  it('a message with none sends no answers field in either chat', async () => {
    const { answers: _answers, ...plain } = REQUEST;
    expect(await bodyOf(plain)).not.toHaveProperty('answers');
    vi.mocked(streamSSERequest).mockReset();
    expect(await bodyOf({ ...plain, agentId: 'agent-1', chatMode: 'agent:auto' })).not.toHaveProperty('answers');
  });
});
