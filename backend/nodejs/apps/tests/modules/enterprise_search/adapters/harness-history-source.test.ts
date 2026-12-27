import { expect } from 'chai';
import sinon from 'sinon';
import { HarnessHistorySource } from '../../../../src/libs/repositories/agent-harness/history-source/mongo';
import {
  ConversationRepository,
  setConversationRepository,
} from '../../../../src/libs/repositories/conversation';
import { asOfItsOwner } from '../../../../src/libs/repositories/conversation/chat-files';

const REF = {
  orgId: '507f1f77bcf86cd799439011',
  sessionId: '507f1f77bcf86cd799439012',
};

/** The session as the conversation repository reads it with its harness fields, or no session. */
const stubLedgerRow = (row: { nextSeq?: number; harnessLedger?: unknown; rev?: number } | null) =>
  row === null
    ? null
    : {
        session: { _id: REF.sessionId, ...(row.rev !== undefined ? { rev: row.rev } : {}) },
        sessionType: 'chat',
        nextSeq: row.nextSeq ?? 0,
        ...(row.harnessLedger !== undefined ? { harnessLedger: row.harnessLedger } : {}),
      };

/** A conversation repository holding one session's row and messages; the history source reads only through it. */
const repository = (row: ReturnType<typeof stubLedgerRow>, messages: unknown[]) => {
  const fake = {
    findHarnessSession: sinon.stub().resolves(row),
    listMessages: sinon.stub().resolves(messages.map((dto) => ({ dto }))),
  };
  setConversationRepository(fake as unknown as ConversationRepository);
  return fake;
};

describe('HarnessHistorySource', () => {
  afterEach(() => {
    sinon.restore();
    setConversationRepository();
  });

  it('reads messages as the history a model is sent, with the stored ledger stripped to its fields', async () => {
    const tx = { store: 'mongo', session: { id: 'tx' } };
    const repo = repository(
      stubLedgerRow({
        nextSeq: 2,
        harnessLedger: { seq: 2, digest: 'sha256:x', diverged: false, _id: 'junk' },
      }),
      [
        { seq: 1, messageType: 'user_query', content: 'hi', createdAt: new Date(0) },
        { seq: 2, messageType: 'error', content: 'boom' },
      ],
    );

    const history = await new HarnessHistorySource().read(REF as never, tx as never);

    // #4492: the ledger row is read in the caller's org only, in the caller's transaction.
    expect(repo.findHarnessSession.firstCall.args).to.deep.equal([REF.sessionId, REF.orgId, {}, tx]);
    expect(repo.listMessages.firstCall.args[0]).to.equal(REF.sessionId);
    expect(repo.listMessages.firstCall.args[1]).to.deep.include({ orgId: REF.orgId, withLabels: true });
    expect(repo.listMessages.firstCall.args[2]).to.equal(tx);
    expect(history.lastSeq).to.equal(2);
    expect(history.ledger).to.deep.equal({ seq: 2, digest: 'sha256:x' });
    expect(history.messages).to.have.length(2);
    expect(history.messages[0]).to.deep.include({ seq: 1 });
    expect(history.messages[0]!.turns).to.deep.equal([
      { content: 'hi', role: 'user_query' },
    ]);
    // An error message is never sent to the model, and nothing reached it.
    expect(history.messages[1]).to.deep.equal({ seq: 2, turns: [], provenance: null });
    // UX2: a user's turn is its own words.
    expect(history.messages[0]!.provenance).to.deep.equal({ complete: true, sources: [] });
  });

  it('seals each entry with its row and the version of its text, as the legacy stream sends history', async () => {
    const question = '507f1f77bcf86cd799439021';
    const answer = '507f1f77bcf86cd799439022';
    repository(stubLedgerRow({ nextSeq: 3, rev: 5 }), [
      { _id: question, seq: 1, messageType: 'user_query', content: 'hi' },
      { _id: answer, seq: 2, messageType: 'bot_response', content: 'hello', labelVer: '507f1f77bcf86cd799439031' },
      // An answer the model is given nothing of names no row.
      { _id: '507f1f77bcf86cd799439023', seq: 3, messageType: 'bot_response', content: '' },
    ]);

    const history = await new HarnessHistorySource().read(REF as never, {} as never);

    expect(history.messages.map((message) => message.turns)).to.deep.equal([
      [{ content: 'hi', role: 'user_query', _ref: question, _ver: 'legacy', _pub: false }],
      [{ content: 'hello', role: 'bot_response', _ref: answer, _ver: '507f1f77bcf86cd799439031', _pub: false }],
      [{ content: '', role: 'bot_response' }],
    ]);
    // The session's change counter is the writer's to stamp with; the history does not carry it.
    expect(history).to.not.have.property('rev');
  });

  it('keeps the diverged mark and reads an unledgered session as such', async () => {
    repository(stubLedgerRow({ harnessLedger: { seq: 3, digest: 'd', diverged: true } }), []);
    const diverged = await new HarnessHistorySource().read(REF as never, {} as never);
    expect(diverged.ledger).to.deep.equal({ seq: 3, digest: 'd', diverged: true });
    expect(diverged.lastSeq).to.equal(0);

    repository(null, []);
    const none = await new HarnessHistorySource().read(REF as never, {} as never);
    expect(none).to.deep.equal({ messages: [], lastSeq: 0, ledger: null });
  });

  it('says whose turn it is when the chat loop stored it for someone but the owner, and nothing for the owner', async () => {
    const OWNER = '507f1f77bcf86cd799439041';
    const BOB = '507f1f77bcf86cd799439042';
    const rows = [
      { seq: 1, messageType: 'user_query', content: 'a', authorUserId: OWNER },
      { seq: 2, messageType: 'bot_response', content: 'b', requestedBy: OWNER },
      { seq: 3, messageType: 'user_query', content: 'c' },
      { seq: 4, messageType: 'user_query', content: 'd', authorUserId: BOB },
      { seq: 5, messageType: 'bot_response', content: 'e', requestedBy: BOB },
      { seq: 6, messageType: 'user_query', content: 'f', senderId: BOB },
    ];
    const senders = async (ref: object, accounted?: { lastSeq: number; ledger: null }) =>
      (await new HarnessHistorySource().read(ref as never, {} as never, accounted)).messages.map((m) => m.turns[0]!['sender'] ?? null);
    const expected = [null, null, null, `p_${BOB}`, `p_${BOB}`, `p_${BOB}`];

    const row = stubLedgerRow({ nextSeq: 6 })!;
    repository({ ...row, session: { ...row.session, userId: OWNER } } as never, rows);
    expect(await senders(REF)).to.deep.equal(expected);
    expect(await senders({ ...REF, ownerId: OWNER }, { lastSeq: 6, ledger: null })).to.deep.equal(expected);
    // With no owner known, a turn that names someone is never taken for the owner's.
    expect(await senders(REF, { lastSeq: 6, ledger: null })).to.deep.equal([`p_${OWNER}`, `p_${OWNER}`, null, `p_${BOB}`, `p_${BOB}`, `p_${BOB}`]);
  });

  it("takes the rows a chat was copied with for the copy's owner's, whoever asked in the original, and no row after them", async () => {
    const OWNER = '507f1f77bcf86cd799439041';
    const BOB = '507f1f77bcf86cd799439042';
    const row = stubLedgerRow({ nextSeq: 5 })!;
    repository({ ...row, session: { ...row.session, userId: OWNER } } as never, [
      { seq: 1, messageType: 'user_query', content: 'a', copied: true },
      { seq: 2, messageType: 'bot_response', content: 'b', requestedBy: BOB, copied: true },
      { seq: 3, messageType: 'bot_response', content: 'c', requestedBy: BOB, senderId: BOB, copied: true },
      { seq: 4, messageType: 'user_query', content: 'd', authorUserId: BOB },
      { seq: 5, messageType: 'bot_response', content: 'e', requestedBy: BOB },
    ]);
    const { messages } = await new HarnessHistorySource().read(REF as never, {} as never);
    expect(messages.map((m) => m.turns[0]!['sender'] ?? null)).to.deep.equal([null, null, `p_${BOB}`, `p_${BOB}`, `p_${BOB}`]);
  });

  it('keeps the rows a chat was copied with as those of the owner of their time, once that chat was handed over', async () => {
    const OWNER = '507f1f77bcf86cd799439041';
    const EARLIER = '507f1f77bcf86cd799439043';
    const ASKER = '507f1f77bcf86cd799439042';
    const rows = [
      { seq: 1, messageType: 'user_query', content: 'a', copied: true },
      { seq: 2, messageType: 'bot_response', content: 'b', copied: true },
      { seq: 3, messageType: 'user_query', content: 'c', authorUserId: EARLIER, copied: true },
      { seq: 4, messageType: 'bot_response', content: 'd', requestedBy: ASKER, copied: true },
      { seq: 5, messageType: 'user_query', content: 'e' },
    ];
    const row = stubLedgerRow({ nextSeq: 5 })!;
    const repo = repository({ ...row, session: { ...row.session, userId: OWNER } } as never, []);
    const chat = { ownerId: OWNER, handedOver: [{ from: EARLIER, seq: 4 }] };
    repo.listMessages.callsFake(async (_id: string, read: { withSenders?: boolean }) =>
      rows.map((dto) => ({ dto: asOfItsOwner(dto, chat, read.withSenders) })),
    );
    const { messages } = await new HarnessHistorySource().read(REF as never, {} as never);
    expect(messages.map((m) => m.turns[0]!['sender'] ?? null)).to.deep.equal([...Array<string>(4).fill(`p_${EARLIER}`), null]);
  });

  it('PERF-E3: with the counter and ledger its transaction holds, reads the messages only', async () => {
    const repo = repository(null, [{ seq: 1, messageType: 'user_query', content: 'hi' }]);
    const accounted = { lastSeq: 1, ledger: { seq: 1, digest: 'd1' } };
    const history = await new HarnessHistorySource().read(REF as never, {} as never, accounted);
    expect(repo.findHarnessSession.called).to.equal(false);
    expect(history).to.deep.include(accounted);
    expect(history.messages).to.have.length(1);
  });
});
