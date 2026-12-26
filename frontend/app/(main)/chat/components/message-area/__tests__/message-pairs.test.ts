import { describe, it, expect } from 'vitest';
import { allProjectSourcesOff, buildMessagePairs, keepUnchangedPairs, retryTurnMessage } from '../message-pairs';
import type { CitationMaps } from '../response-tabs/citations';

const EMPTY_CITATION_MAPS = {
  citations: {},
  sources: {},
  sourcesOrder: [],
  citationsOrder: {},
} as unknown as CitationMaps;

const OPTIONS = {
  isStreaming: false,
  streamingQuestion: '',
  pendingCollections: [],
  regenerateMessageId: null,
  emptyCitationMaps: EMPTY_CITATION_MAPS,
};

const user = (id: string, text: string) => ({
  id,
  role: 'user',
  content: [{ type: 'text', text }],
});

const assistant = (id: string, text: string) => ({
  id,
  role: 'assistant',
  content: [{ type: 'text', text }],
  metadata: { custom: { messageId: id } },
});

describe('buildMessagePairs: an answer still running on the server after a reload', () => {
  const reloaded = [user('u1', 'First question'), assistant('a1', 'First answer.'), user('u2', 'Asked just before the reload')];

  it('shows the newest question as a live answer, not a bare question', () => {
    const pairs = buildMessagePairs(reloaded, { ...OPTIONS, remoteRunInProgress: true });

    expect(pairs).toHaveLength(2);
    expect(pairs[1].question).toBe('Asked just before the reload');
    expect(pairs[1].isStreaming).toBe(true);
    expect(pairs[1].unanswered).toBe(false);
    expect(pairs[0].isStreaming).toBe(false);
    // Joined part-way: its trail shows no elapsed time this page did not see.
    expect(pairs[1].resumed).toBe(true);
    expect(pairs[0].resumed).toBeUndefined();
  });

  it('leaves a settled thread as it was', () => {
    const pairs = buildMessagePairs(reloaded, { ...OPTIONS, remoteRunInProgress: false });

    expect(pairs[1].isStreaming).toBe(false);
    expect(pairs[1].unanswered).toBe(true);
    expect(pairs[1].resumed).toBeUndefined();
  });

  it('does not mark an older question that has no answer', () => {
    const pairs = buildMessagePairs(
      [user('u1', 'Old and unanswered'), user('u2', 'Newest')],
      { ...OPTIONS, remoteRunInProgress: true },
    );

    expect(pairs[0].isStreaming).toBe(false);
    expect(pairs[0].unanswered).toBe(true);
    expect(pairs[1].isStreaming).toBe(true);
  });

  it('keeps a stream this tab holds in charge of the live state', () => {
    const pairs = buildMessagePairs(reloaded, { ...OPTIONS, isStreaming: true, remoteRunInProgress: true });

    expect(pairs[1].unanswered).toBe(true);
  });
});

describe('buildMessagePairs', () => {
  it('pairs each question with the answer that follows it', () => {
    const pairs = buildMessagePairs(
      [user('u1', 'First question'), assistant('a1', 'First answer.')],
      OPTIONS
    );

    expect(pairs).toHaveLength(1);
    expect(pairs[0].question).toBe('First question');
    expect(pairs[0].answer).toBe('First answer.');
    expect(pairs[0].unanswered).toBeUndefined();
  });

  // Stop before the first token drops the empty assistant placeholder, and a
  // reload drops the empty stopped reply the backend saved. Both leave the
  // question as the last message, and it has to stay on screen.
  it('keeps a question that no answer follows', () => {
    const pairs = buildMessagePairs(
      [
        user('u1', 'First question'),
        assistant('a1', 'First answer.'),
        user('u2', 'A question that never gets an answer'),
      ],
      OPTIONS
    );

    expect(pairs).toHaveLength(2);
    expect(pairs[1].question).toBe('A question that never gets an answer');
    expect(pairs[1].answer).toBe('');
    expect(pairs[1].unanswered).toBe(true);
    expect(pairs[1].status).toBeUndefined();
    expect(pairs[1].isStreaming).toBe(false);
  });

  // The stopped question is not the last message for long: the next send
  // puts it in the middle of the thread, and so does a reload once the
  // follow-up has been saved. It has to stay where it was asked.
  it('keeps an unanswered question once later turns follow it', () => {
    const pairs = buildMessagePairs(
      [
        user('u1', 'First question'),
        assistant('a1', 'First answer.'),
        user('u2', 'A question that never gets an answer'),
        user('u3', 'Follow-up question'),
        assistant('a3', 'Follow-up answer.'),
      ],
      OPTIONS
    );

    expect(pairs.map((p) => p.question)).toEqual([
      'First question',
      'A question that never gets an answer',
      'Follow-up question',
    ]);
    expect(pairs[1].unanswered).toBe(true);
    expect(pairs[2].answer).toBe('Follow-up answer.');
  });

  it('does not duplicate the question while its answer is still streaming', () => {
    const pairs = buildMessagePairs(
      [user('u1', 'Live question'), { id: 'a1', role: 'assistant', content: [{ type: 'text', text: '' }] }],
      { ...OPTIONS, isStreaming: true, streamingQuestion: 'Live question' }
    );

    expect(pairs).toHaveLength(1);
    expect(pairs[0].isStreaming).toBe(true);
    expect(pairs[0].unanswered).toBeUndefined();
  });

  it('streams a resume onto the matching older card row, not the last greeting', () => {
    const pairs = buildMessagePairs(
      [
        user('u1', 'ask me question'),
        assistant('a1', ''),
        user('u2', 'hiii'),
        assistant('a2', 'Hi! How can I help you today?'),
      ],
      { ...OPTIONS, isStreaming: true, streamingQuestion: 'ask me question' }
    );

    expect(pairs).toHaveLength(2);
    expect(pairs[0].isStreaming).toBe(true);
    expect(pairs[1].isStreaming).toBe(false);
  });

  it("carries a failed reply's error code and details to its pair", () => {
    const streamError = { code: 'mcp_server_config_missing', details: { servers: [] } };
    const pairs = buildMessagePairs(
      [
        user('u1', 'Q'),
        { id: 'a1', role: 'assistant', content: [{ type: 'text', text: 'Connect it' }], metadata: { custom: { streamError } } },
      ],
      OPTIONS,
    );

    expect(pairs[0].streamError).toEqual(streamError);
  });

  it("shows the partial-search note from each answer's own flag, not from the last answer", () => {
    const flagged = { ...assistant('a1', 'Old.'), metadata: { custom: { messageId: 'a1', searchDegraded: true } } };
    const pairs = buildMessagePairs(
      [user('u1', 'Q1'), flagged, user('u2', 'Q2'), assistant('a2', 'New.')],
      OPTIONS,
    );

    expect(pairs.map((p) => p.searchDegraded)).toEqual([true, false]);
  });

  it("shows the access notices from each answer's own record, not from the last answer", () => {
    const notices = [{ code: 'permissions_updating' }];
    const flagged = { ...assistant('a1', 'Old.'), metadata: { custom: { messageId: 'a1', accessNotices: notices } } };
    const pairs = buildMessagePairs(
      [user('u1', 'Q1'), flagged, user('u2', 'Q2'), assistant('a2', 'New.')],
      OPTIONS,
    );

    expect(pairs.map((p) => p.accessNotices)).toEqual([notices, undefined]);
  });
});

describe('keepUnchangedPairs', () => {
  it('keeps the previous object for a row whose fields did not change', () => {
    const messages = [user('u1', 'Q1'), assistant('a1', 'A1'), user('u2', 'Q2'), assistant('a2', 'A2')];
    const first = buildMessagePairs(messages, OPTIONS);
    const previous = new Map(first.map((p) => [p.key, p]));

    const next = keepUnchangedPairs(
      previous,
      buildMessagePairs([...messages.slice(0, 3), assistant('a2', 'A2, edited')], OPTIONS),
    );

    expect(next[0]).toBe(first[0]);
    expect(next[1]).not.toBe(first[1]);
    expect(next[1].answer).toBe('A2, edited');
  });
});

describe('retryTurnMessage', () => {
  const attachment = {
    recordId: 'r1',
    recordName: 'plan.pdf',
    mimeType: 'application/pdf',
    extension: 'pdf',
    virtualRecordId: 'v1',
  };

  it('resends the text with its attachments and collections', () => {
    const collections = [{ id: 'kb-1', name: 'Policies', kind: 'recordGroup' as const }];
    expect(retryTurnMessage({ question: 'Summarise', attachments: [attachment], collections })).toEqual({
      role: 'user',
      content: [{ type: 'text', text: 'Summarise' }],
      metadata: { custom: { collections, attachments: [attachment] } },
      startRun: true,
    });
  });

  it('keeps an attachment-only turn sendable', () => {
    const message = retryTurnMessage({ question: '', attachments: [attachment] });
    expect(message.metadata.custom.attachments).toEqual([attachment]);
    expect(message.metadata.custom.collections).toBeUndefined();
  });

  it('with an exact scope, an unscoped turn stays unscoped and a scoped one keeps its own', () => {
    const scope = { apps: [{ id: 'app-1', name: 'Drive', nodeType: 'app', connector: 'DRIVE' }], kb: [] };
    expect(retryTurnMessage({ question: 'Q', exactScope: true }).metadata.custom.resendFilters).toEqual({ apps: [], kb: [] });
    expect(retryTurnMessage({ question: 'Q', exactScope: true, appliedFilters: scope }).metadata.custom.resendFilters).toEqual(scope);
    expect(retryTurnMessage({ question: 'Q' }).metadata.custom.resendFilters).toBeUndefined();
  });

  it('rebuilds collections from the filters a reloaded turn was answered with', () => {
    const message = retryTurnMessage({
      question: 'Q',
      appliedFilters: {
        apps: [{ id: 'app-1', name: 'Drive', nodeType: 'app', connector: 'DRIVE' }],
        kb: [{ id: 'kb-1', name: 'Policies', nodeType: 'kb', connector: 'KB' }],
      },
    });
    expect(message.metadata.custom.collections).toEqual([
      { id: 'app-1', name: 'Drive', kind: 'collectionRoot' },
      { id: 'kb-1', name: 'Policies', kind: 'recordGroup' },
    ]);
  });
});

describe('allProjectSourcesOff', () => {
  const project = { projectId: 'p-1', threadAgentId: null };
  it('is a project question stored with no place, which only every source off leaves', () => {
    expect(allProjectSourcesOff(project, { apps: [], kb: [] })).toBe(true);
  });
  it('is not a question that says nobody narrowed the project', () => {
    expect(allProjectSourcesOff(project, { apps: [], kb: [], narrowed: false, createdAfter: '2026-01-01' })).toBe(false);
    expect(allProjectSourcesOff(project, { apps: [], kb: [], narrowed: true })).toBe(true);
  });
  it('is a question that lists only sources shown without their id, which are not sent again', () => {
    const hidden = { redacted: true, name: 'Restricted source' } as never;
    expect(allProjectSourcesOff(project, { apps: [hidden], kb: [hidden] })).toBe(true);
    expect(allProjectSourcesOff(project, { apps: [hidden, { id: 'a', name: 'A', nodeType: 'app', connector: '' }], kb: [] })).toBe(false);
  });
  it('is not a question with a place, one stored with no scope, one outside a project or one with an agent', () => {
    expect(allProjectSourcesOff(project, { apps: [{ id: 'a', name: 'A', nodeType: 'app', connector: '' }], kb: [] })).toBe(false);
    expect(allProjectSourcesOff(project, undefined)).toBe(false);
    expect(allProjectSourcesOff({ projectId: null, threadAgentId: null }, { apps: [], kb: [] })).toBe(false);
    expect(allProjectSourcesOff({ projectId: 'p-1', threadAgentId: 'ag' }, { apps: [], kb: [] })).toBe(false);
  });
});
