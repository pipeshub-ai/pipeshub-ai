import { afterEach, describe, expect, it, vi } from 'vitest';
import type { ConversationMessage } from '@/chat/types';
import { chatExtension } from '@/config';
import { buildMessagePairs } from '../components/archived-chat-view';

describe('archived chat message pairs', () => {
  it('builds citation maps from the answer citations', () => {
    const [pair] = buildMessagePairs([
      { _id: 'q1', messageType: 'user_query', content: 'What about it?' },
      {
        _id: 'a1',
        messageType: 'bot_response',
        content: 'It is [1].',
        citations: [{ citationId: 'c1', citationData: { _id: 'c1', content: 'chunk', chunkIndex: 1, metadata: { recordId: 'r1', recordName: 'Doc' } } }],
      },
    ] as unknown as ConversationMessage[]);
    expect(pair?.answer).toBe('It is [1].');
    expect(Object.keys(pair?.citationMaps.citations ?? {})).toHaveLength(1);
  });

  it('keeps an unanswered question and skips an empty answer instead of pairing it as a question', () => {
    const pairs = buildMessagePairs([
      { _id: 'q1', messageType: 'user_query', content: 'hi' },
      { _id: 'a1', messageType: 'bot_response', content: '' },
      { _id: 'q2', messageType: 'user_query', content: 'again' },
    ] as unknown as ConversationMessage[]);
    expect(pairs.map((p) => [p.key, p.answer])).toEqual([['q1', ''], ['q2', '']]);
    expect(Object.keys(pairs[0]?.citationMaps.citations ?? {})).toHaveLength(0);
  });
});

describe('a row only the chat extension knows', () => {
  afterEach(() => vi.restoreAllMocks());

  /** An extension with one row type of its own, a remark; it names every writer it is given. */
  const withRemarks = () => {
    vi.spyOn(chatExtension.history, 'mapRow').mockImplementation((msg) =>
      String(msg.messageType) === 'remark' ? { id: msg._id, role: 'system', content: msg.content } : undefined,
    );
    vi.spyOn(chatExtension.pairs, 'standalonePair').mockImplementation((row, _index, { emptyCitationMaps }) => ({
      key: row.id ?? '',
      question: String(row.content),
      answer: '',
      citationMaps: emptyCitationMaps,
      isStreaming: false,
    }));
    vi.spyOn(chatExtension.answer, 'questionAuthorName').mockImplementation(
      (custom) => (custom as { author?: { displayName?: string } }).author?.displayName ?? null,
    );
  };
  const rows = [
    { _id: 'q1', messageType: 'user_query', content: 'What about it?', authorUserId: 'me' },
    { _id: 'r1', messageType: 'remark', content: 'Lunch?', authorUserId: 'ann' },
    { _id: 'a1', messageType: 'bot_response', content: 'It is fine.' },
    { _id: 'r2', messageType: 'remark', content: 'Yes', authorUserId: 'me' },
    { _id: 'r3', messageType: 'remark', content: 'Late', authorUserId: 'gone' },
  ] as unknown as ConversationMessage[];

  it('stands in its place with who wrote it, and the question before it keeps its answer', () => {
    withRemarks();
    const pairs = buildMessagePairs(rows, { me: 'me', names: new Map([['ann', 'Ann Lee']]) });
    expect(pairs.map((p) => [p.question, p.answer, p.message])).toEqual([
      ['What about it?', 'It is fine.', undefined],
      ['Lunch?', '', true],
      ['Yes', '', true],
      ['Late', '', true],
    ]);
    // A writer whose name isn't known is not taken for the reader.
    expect(pairs.map((p) => p.author)).toEqual([null, 'Ann Lee', null, undefined]);
  });

  it('a question somebody else asked has their name, with no extension to say it', () => {
    const [pair] = buildMessagePairs([{ ...rows[0]!, authorUserId: 'ann' }] as ConversationMessage[], {
      me: 'me',
      names: new Map([['ann', 'Ann Lee']]),
    });
    expect(pair?.author).toBe('Ann Lee');
  });

  it('is not shown where no extension knows it', () => {
    vi.spyOn(chatExtension.history, 'mapRow').mockReturnValue(undefined);
    expect(buildMessagePairs(rows).map((p) => p.key)).toEqual(['q1']);
  });
});
