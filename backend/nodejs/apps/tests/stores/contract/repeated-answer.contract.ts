/**
 * An answer that repeats an earlier one is shown to who is shown that one. A shared chat has two answers: the first cites
 * a file, the second repeats its figure and names nothing, or another file. The rows are as an earlier version stored
 * them, with no label and no list of what was read. Once the file is deleted and the first answer emptied, the second is
 * its asker's alone, in the chat and after a copy of it was made.
 *
 * Real: the routes, the guards, the rows, the removal of a deleted file. Stand-in: the AI backend and its access check.
 */
import { expect } from 'chai';
import sinon from 'sinon';
import { randomUUID } from 'node:crypto';
import type { ConversationRepository } from '../../../src/libs/repositories/conversation';
import * as handlers from '../../../src/modules/enterprise_search/controller/es_controller';
import { accessCheckBreakers } from '../../../src/modules/enterprise_search/utils/access-check-breaker';
import { getMessages } from '../../../src/modules/enterprise_search/utils/utils';
import { registerUpstreams } from '../../../src/libs/http/upstream-call';
import { registerAppUpstreams } from '../../../src/modules/tokens_manager/config/config';
import { FakeAIBackend, FakeSSEResponse } from '../../modules/enterprise_search/controller/chat-test-harness';
import { behindGuard, realGuards } from '../../modules/enterprise_search/helpers/guarded-chat';
import { turnDeps } from '../../modules/enterprise_search/helpers/turn-deps';
import { inOrg } from '../pg-store-harness';

export interface RepeatedAnswerFixture {
  repo: ConversationRepository;
  newId(): string;
  /** Takes from the chat's rows what earlier versions did not store: the label, what was read or given, the run and its people. */
  asStoredBefore(chatId: string): Promise<unknown>;
}

const APP = {
  aiBackend: 'http://ai.test', connectorBackend: 'http://conn.test', iamBackend: 'http://iam.test',
  jwtSecret: 'test-jwt-secret', scopedJwtSecret: 'test-scoped-secret',
} as never;
const FIRST = 'ALPHA the figure in the file is 42';
const SECOND = 'BRAVO as I said, the figure is 42';
const OTHER_FILE = 'rec-other-file';

interface Chat { id: string; org: string; asker: string; reader: string; file: string }
interface Access { open: string[]; deleted?: string[] }

const search = (id: string): object => ({
  type: 'tool_call', toolCallId: 'call_1', toolName: 'knowledgegraph__search', args: '{"query":"plan"}', status: 'completed',
  runId: 'run-1', argsSummary: 'plan', resultPreview: `Record ID: ${id}\nName: Plan\nType: FILE\nBlock 1: the figure is 42`, resultSummary: '1 record',
});
const cite = (id: string): object => ({
  content: 'the figure is 42', chunkIndex: 1, citationType: 'vectordb|document',
  metadata: { recordId: id, recordName: 'Plan', origin: 'CONNECTOR', mimeType: 'application/pdf' },
});
const said = (text: string, ...steps: object[]): object => ({ parts: [...steps, { type: 'text', content: text, isFinal: true, runId: 'run-1' }] });
const SECOND_ANSWERS: Record<string, (file: string) => object> = {
  'text alone': () => said(SECOND),
  'a step that names another file': () => said(SECOND, search(OTHER_FILE)),
  'a step that names the file': (file) => said(SECOND, search(file)),
  'a citation of another file': () => ({ ...said(SECOND, search(OTHER_FILE)), citations: [cite(OTHER_FILE)] }),
};

export function describeRepeatedAnswerContract(fx: RepeatedAnswerFixture): void {
  let ai: FakeAIBackend;
  const answersAs = ({ open, deleted = [] }: Access): void => {
    (globalThis.fetch as unknown as { restore?: () => void }).restore?.();
    accessCheckBreakers.reset();
    ai = new FakeAIBackend();
    ai.install();
    ai.replyWith(/\/chat\/records\/access/, ({ body }: any) => {
      const ids: string[] = body.recordIds ?? [];
      return {
        status: 200,
        body: {
          accessible: ids.filter((i) => open.includes(i) && !deleted.includes(i)), accessibleUrls: [], unmatchedUrls: body.webUrls ?? [],
          names: {}, published: [], publishedUnread: [], deleted: ids.filter((i) => deleted.includes(i)), validUntil: Date.now() + 60_000,
        },
      };
    });
  };
  const request = (org: string, user: string, more: object): object => ({
    headers: { authorization: `Bearer ${user}` }, params: {}, body: {}, query: {},
    user: { userId: user, orgId: org, email: 'x@example.com' }, context: { requestId: randomUUID() }, ...more,
  });
  const call = async (chat: Chat, user: string, op: 'read' | 'fork', handler: unknown, more: object): Promise<any> => {
    const out: any = {};
    const res: any = { status: (s: number) => ((out.status = s), res), json: (b: object) => ((out.body = b), res), end: () => res, setHeader: () => res };
    await inOrg(chat.org, () => (behindGuard(realGuards(), op, handler as never, 'chat') as any)(request(chat.org, user, more), res, (e: unknown) => { if (e !== undefined) out.error = e; }), user);
    expect(out.error, op).to.equal(undefined);
    return out.body;
  };
  const ask = async (org: string, user: string, chatId: string | undefined, answer: object): Promise<string> => {
    answersAs({ open: [OTHER_FILE, ...((answer as { opens?: string[] }).opens ?? [])] });
    const res = new FakeSSEResponse();
    let failed: unknown;
    const deps = turnDeps({ appConfig: APP } as never);
    const handler = chatId ? behindGuard(realGuards(), 'send', handlers.addMessageStream(APP, deps as never) as never, 'chat') : handlers.streamChat(APP, deps as never);
    const done = (inOrg(org, () => (handler as any)(request(org, user, { params: chatId ? { conversationId: chatId } : {}, body: { query: 'the figure?' } }), res, (e: unknown) => { failed = e; }), user) as Promise<unknown>).catch((e) => { failed = e; });
    while (ai.streamCalls.length === 0 && !res.writableEnded && failed === undefined) await new Promise((r) => setTimeout(r, 5));
    expect(failed, 'the question is taken').to.equal(undefined);
    ai.send('RUN_FINISHED', { runId: 'run-1', result: { confidence: 'High', citations: [], ...answer } });
    ai.finish();
    await done;
    await res.ended;
    return res.body;
  };
  const make = async (kind: string): Promise<Chat> => {
    const chat: Chat = { id: '', org: fx.newId(), asker: fx.newId(), reader: fx.newId(), file: `rec-${fx.newId()}` };
    const opens = [chat.file];
    const body = await ask(chat.org, chat.asker, undefined, { opens, answer: FIRST, ...said(FIRST, search(chat.file)), citations: [cite(chat.file)] });
    chat.id = /"(?:conversationId|_id)"\s*:\s*"([0-9a-f]{24})"/.exec(body)?.[1] ?? '';
    await ask(chat.org, chat.asker, chat.id, { opens, answer: SECOND, ...SECOND_ANSWERS[kind]!(chat.file) });
    await inOrg(chat.org, () => fx.repo.setSharing({ kind: 'chat' }, chat.id, { isShared: true, sharedWith: [{ userId: chat.reader, accessLevel: 'read' }], orgId: chat.org } as never), chat.asker);
    await fx.asStoredBefore(chat.id);
    return chat;
  };
  const rowsOf = (chat: Chat): Promise<any[]> => inOrg(chat.org, () => getMessages(chat.id, { orgId: chat.org } as never)) as Promise<any[]>;
  /** Which answers `user`'s page of the chat holds, by their words. */
  const sees = async (chat: Chat, user: string, access: Access): Promise<string[]> => {
    answersAs(access);
    const body = await call(chat, user, 'read', handlers.getConversationById(APP), { params: { conversationId: chat.id }, query: { page: '1', limit: '100' } });
    const text = JSON.stringify(body.conversation.messages);
    return [FIRST, SECOND].filter((answer) => text.includes(answer.slice(0, 5)));
  };
  /** The file is deleted, and what the chats took from it is removed, as the clean-up job does. */
  const remove = (chat: Chat): Promise<unknown> => inOrg(chat.org, () => handlers.redactRecordsEverywhere(chat.org, [chat.file], {} as never)) as Promise<unknown>;

  before(() => registerAppUpstreams(APP));
  after(() => { sinon.restore(); registerUpstreams({}); });

  for (const kind of Object.keys(SECOND_ANSWERS)) {
    describe(`the second answer: ${kind}`, () => {
      it('while the file is stored: both answers go by it', async () => {
        const chat = await make(kind);
        const { asker, reader, file } = chat;
        expect(await sees(chat, reader, { open: [OTHER_FILE] }), 'a reader without the file').to.deep.equal([]);
        expect(await sees(chat, reader, { open: [OTHER_FILE, file] }), 'a reader with the file').to.deep.equal([FIRST, SECOND]);
        expect(await sees(chat, asker, { open: [OTHER_FILE, file] }), 'the asker').to.deep.equal([FIRST, SECOND]);
        expect(await sees(chat, asker, { open: [OTHER_FILE] }), 'the asker without the file').to.deep.equal([]);
      });

      for (const isRemoved of [false, true])
        for (const who of ['reader', 'asker'] as const)
          it(`once the file is deleted${isRemoved ? ' and the first answer emptied' : ''}: the ${who} is shown ${isRemoved && who === 'asker' ? 'the second answer' : 'no answer'}`, async () => {
            const chat = await make(kind);
            if (isRemoved) {
              await remove(chat);
              expect(JSON.stringify(await rowsOf(chat)), 'the first answer is emptied').to.not.include(FIRST);
            }
            expect(await sees(chat, chat[who], { open: [OTHER_FILE], deleted: [chat.file] })).to.deep.equal(isRemoved && who === 'asker' ? [SECOND] : []);
          });

      it('after its asker copied the chat, and after the next removal, the reader is shown what they were before', async () => {
        const chat = await make(kind);
        await remove(chat);
        const second = (await rowsOf(chat)).filter((row) => row.messageType === 'bot_response')[1];
        const gone = { open: [OTHER_FILE], deleted: [chat.file] };
        answersAs(gone);
        await call(chat, chat.asker, 'fork', handlers.forkConversation(APP), { params: { conversationId: chat.id, messageId: String(second._id) }, method: 'POST' });
        expect(await sees(chat, chat.reader, gone), 'after the copy').to.deep.equal([]);
        await remove(chat);
        expect(await sees(chat, chat.reader, gone), 'after the next removal').to.deep.equal([]);
      });
    });
  }
}
