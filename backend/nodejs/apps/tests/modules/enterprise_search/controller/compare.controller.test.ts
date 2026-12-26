import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { asAccount } from '../../../../src/libs/context/orgContext';
import {
  setConversationRepository,
  type ChatSessionDto,
  type ConversationRepository,
} from '../../../../src/libs/repositories/conversation';
import { ConflictError } from '../../../../src/libs/errors/http.errors';
import * as drain from '../../../../src/libs/repositories/drain';
import { comparedAnswers } from '../../../../src/modules/enterprise_search/utils/compared-answers';
import * as fork from '../../../../src/modules/enterprise_search/utils/fork-conversation';
import * as forkArtifacts from '../../../../src/modules/enterprise_search/utils/fork-artifacts';
import { CONVERSATION_STATUS } from '../../../../src/modules/enterprise_search/constants/constants';
import {
  chooseCompare,
  createCompareBranchHandler,
  listCompareBranches,
  purgeBranchArtifacts,
} from '../../../../src/modules/enterprise_search/controller/compare.controller';

const ORG = 'bbbbbbbbbbbbbbbbbbbbbbbb';
const USER = 'aaaaaaaaaaaaaaaaaaaaaaaa';
const PARENT = 'cccccccccccccccccccccccc';
const BRANCH = 'dddddddddddddddddddddddd';
const MSG = 'eeeeeeeeeeeeeeeeeeeeeeee';
const me = { userId: USER, orgId: ORG };

interface Result {
  status?: number;
  body?: unknown;
  error?: { statusCode?: number; name?: string; message?: string };
}

const parent = (extra: Partial<ChatSessionDto> = {}): ChatSessionDto =>
  ({
    _id: PARENT,
    orgId: ORG,
    userId: USER,
    status: CONVERSATION_STATUS.COMPLETE,
    ...extra,
  }) as ChatSessionDto;

const branch = (extra: Partial<ChatSessionDto> = {}): ChatSessionDto =>
  ({
    _id: BRANCH,
    orgId: ORG,
    userId: USER,
    compareOf: PARENT,
    compareFromMessageId: MSG,
    metadata: { compareFromSeq: 3 },
    status: CONVERSATION_STATUS.COMPLETE,
    ...extra,
  }) as ChatSessionDto;

const call = async (
  handler: (req: any, res: any, next: any) => Promise<void>,
  params: Record<string, string>,
  body: Record<string, unknown> = {},
): Promise<Result> => {
  const out: Result = {};
  const res = {
    status(code: number) {
      out.status = code;
      return { json: (b: unknown) => (out.body = b) };
    },
  };
  await asAccount(ORG, USER, 'test', () =>
    handler(
      { user: me, params, body, context: { requestId: 'r' }, headers: {} },
      res,
      (e: any) => (out.error = e),
    ),
  );
  return out;
};

describe('compare.controller', () => {
  let repo: { [K in keyof ConversationRepository]?: sinon.SinonStub };

  beforeEach(() => {
    repo = {
      findOwned: sinon.stub().resolves(parent()),
      findMessage: sinon.stub().resolves({
        _id: MSG,
        messageType: 'user_query',
        seq: 3,
      }),
      listBranches: sinon.stub().resolves([]),
      listStaleBranches: sinon.stub().resolves([]),
      discardBranches: sinon.stub().resolves(),
      listMessages: sinon.stub().resolves([]),
      countMessages: sinon.stub().resolves(4),
      reserveRun: sinon.stub().resolves({
        sessionId: PARENT,
        runId: 'run-1',
        previousStatus: CONVERSATION_STATUS.COMPLETE,
      }),
      releaseRun: sinon.stub().resolves(),
      recordRunState: sinon.stub().resolves(parent()),
    };
    setConversationRepository(repo as unknown as ConversationRepository);
    sinon.stub(drain, 'refuseIfDraining').resolves(false);
    sinon.stub(fork, 'createCompareBranch').resolves({
      conversation: branch(),
    } as never);
    sinon.stub(fork, 'replaceTurnWithBranch').resolves();
    sinon.stub(fork, 'messagesUpTo').returns(
      (async function* () {
        yield [{}, {}];
      })() as never,
    );
    sinon.stub(fork, 'copyBranchTurnArtifacts').resolves({
      copies: {},
      failed: false,
    } as never);
    sinon.stub(forkArtifacts, 'collectArtifactRefs').returns([]);
  });

  afterEach(() => {
    setConversationRepository();
    sinon.restore();
  });

  it('lists branches of the caller chat and 404s an unknown one', async () => {
    (repo.listBranches as sinon.SinonStub).resolves([branch()]);
    const listed = await call(listCompareBranches(), {
      conversationId: PARENT,
    });
    expect(listed.status).to.equal(200);
    expect(listed.body).to.deep.equal({
      branches: [{ branchConversationId: BRANCH, userMessageId: MSG }],
    });

    (repo.findOwned as sinon.SinonStub).resolves(null);
    const missing = await call(listCompareBranches(), {
      conversationId: PARENT,
    });
    expect(missing.error?.statusCode).to.equal(404);
  });

  it('refuses Compare on an agent chat', async () => {
    (repo.findOwned as sinon.SinonStub).callsFake(async (scope: { kind: string }) =>
      scope.kind === 'agent'
        ? parent({ sessionType: 'agent' } as never)
        : null,
    );
    const out = await call(listCompareBranches(), { conversationId: PARENT });
    expect(out.error?.statusCode).to.equal(400);
  });

  it('creates a branch, sweeps stale ones, and keeps a live sibling', async () => {
    const live = branch({
      _id: 'ffffffffffffffffffffffff',
      status: CONVERSATION_STATUS.INPROGRESS,
      lastActivityAt: Date.now(),
    });
    const stale = branch({
      _id: '111111111111111111111111',
      compareOf: PARENT,
    });
    const tried = branch({ _id: '222222222222222222222222' });
    (repo.listBranches as sinon.SinonStub).callsFake(async () =>
      (fork.createCompareBranch as sinon.SinonStub).called ? [branch()] : [live, tried, stale],
    );
    (repo.listStaleBranches as sinon.SinonStub).resolves([
      stale,
      { ...stale, compareOf: undefined } as ChatSessionDto,
    ]);
    const remove = sinon.stub().resolves();
    const out = await call(
      createCompareBranchHandler({
        copier: () => ({} as never),
        remove,
        removeOne: sinon.stub().resolves(),
      }),
      { conversationId: PARENT },
      { userMessageId: MSG },
    );
    expect(out.status).to.equal(200);
    expect(out.body).to.deep.equal({ branchConversationId: BRANCH });
    const discarded = (repo.discardBranches as sinon.SinonStub).args.flatMap(([, , ids]) => ids as string[]);
    expect(discarded).to.include.members([tried._id, stale._id]);
    expect(discarded).to.not.include(live._id);
    expect(remove.called).to.equal(true);
  });

  it('refuses a branch of a temporary chat, which would outlive it', async () => {
    (repo.findOwned as sinon.SinonStub).resolves(parent({ isTemporary: true } as never));
    const out = await call(createCompareBranchHandler(), { conversationId: PARENT }, { userMessageId: MSG });
    expect(out.error?.statusCode).to.equal(400);
    expect((fork.createCompareBranch as sinon.SinonStub).called).to.equal(false);
  });

  it('drops a raced extra branch and reports the collision', async () => {
    (repo.listBranches as sinon.SinonStub).callsFake(async () =>
      (fork.createCompareBranch as sinon.SinonStub).called
        ? [branch({ _id: '333333333333333333333333' }), branch()]
        : [],
    );
    const out = await call(
      createCompareBranchHandler(),
      { conversationId: PARENT },
      { userMessageId: MSG },
    );
    expect(out.error?.name).to.equal('ConflictError');
    expect(
      (repo.discardBranches as sinon.SinonStub).calledWith(
        ORG,
        PARENT,
        [BRANCH],
      ),
    ).to.equal(true);
  });

  it('404s a missing question on branch create', async () => {
    (repo.findMessage as sinon.SinonStub).resolves(null);
    const out = await call(
      createCompareBranchHandler(),
      { conversationId: PARENT },
      { userMessageId: MSG },
    );
    expect(out.error?.statusCode).to.equal(404);
  });

  it('a branch whose post-commit repair of a deleted record fails is discarded, and the create fails', async () => {
    const repair = sinon.stub(fork, 'redactMarkedCitationRows').rejects(new Error('store down'));
    const out = await call(
      createCompareBranchHandler(),
      { conversationId: PARENT },
      { userMessageId: MSG },
    );
    expect(repair.calledWith(BRANCH, ORG)).to.equal(true);
    expect(out.error).to.exist;
    expect(out.status).to.not.equal(200);
    expect(
      (repo.discardBranches as sinon.SinonStub).calledWith(ORG, PARENT, [BRANCH]),
    ).to.equal(true);
  });

  it('an empty retry of a choice repairs the moved turn before it says already chosen', async () => {
    const repair = sinon.stub(fork, 'redactMarkedCitationRows').resolves();
    (repo.listBranches as sinon.SinonStub).resolves([]);
    const empty = await call(chooseCompare(), { conversationId: PARENT }, { choice: BRANCH });
    expect(repair.calledWith(PARENT, ORG)).to.equal(true);
    expect(empty.body).to.deep.equal({ ok: true, already: true });

    repair.rejects(new Error('store down'));
    const failed = await call(chooseCompare(), { conversationId: PARENT }, { choice: BRANCH });
    expect(failed.error).to.exist;
    expect(failed.body).to.not.deep.equal({ ok: true, already: true });
  });

  it('chooses primary and treats an empty retry as already chosen', async () => {
    const remove = sinon.stub().resolves();
    (repo.listBranches as sinon.SinonStub).resolves([branch()]);
    const primary = await call(
      chooseCompare({
        copier: () => ({} as never),
        remove,
        removeOne: sinon.stub().resolves(),
      }),
      { conversationId: PARENT },
      { choice: 'PRIMARY' },
    );
    expect(primary.status).to.equal(200);
    expect(primary.body).to.deep.equal({ ok: true });

    (repo.listBranches as sinon.SinonStub).resolves([]);
    const empty = await call(
      chooseCompare(),
      { conversationId: PARENT },
      { choice: BRANCH },
    );
    expect(empty.status).to.equal(200);
    expect(empty.body).to.deep.equal({ ok: true, already: true });
  });

  it('404s an unknown branch and 409s a branch with no answer yet', async () => {
    (repo.listBranches as sinon.SinonStub).resolves([branch()]);
    const missing = await call(
      chooseCompare(),
      { conversationId: PARENT },
      { choice: '999999999999999999999999' },
    );
    expect(missing.error?.statusCode).to.equal(404);

    (repo.countMessages as sinon.SinonStub).resolves(2);
    const early = await call(
      chooseCompare(),
      { conversationId: PARENT },
      { choice: BRANCH },
    );
    expect(early.error?.name).to.equal('ConflictError');
  });

  it('keeps the chosen branch turn and releases the run locks', async () => {
    (repo.listBranches as sinon.SinonStub).resolves([branch()]);
    (repo.listMessages as sinon.SinonStub)
      .onFirstCall()
      .resolves([{ dto: { content: 'dropped' } }])
      .onSecondCall()
      .resolves([{ dto: { content: 'kept' } }])
      .onThirdCall()
      .resolves([{ dto: { content: 'dropped' } }]);
    (forkArtifacts.collectArtifactRefs as sinon.SinonStub)
      .onFirstCall()
      .returns([{ artifactId: 'keep-a' }])
      .onSecondCall()
      .returns([{ artifactId: 'drop-a' }, { artifactId: 'keep-a' }]);
    const remove = sinon.stub().resolves();
    const removeOne = sinon.stub().rejects(new Error('blob gone'));
    const out = await call(
      chooseCompare({
        copier: () => ({} as never),
        remove,
        removeOne,
      }),
      { conversationId: PARENT },
      { choice: BRANCH },
    );
    expect(out.status).to.equal(200);
    expect(out.body).to.deep.equal({ ok: true });
    expect((fork.replaceTurnWithBranch as sinon.SinonStub).called).to.equal(
      true,
    );
    expect((repo.releaseRun as sinon.SinonStub).called).to.equal(true);
    expect(removeOne.calledWith('drop-a')).to.equal(true);
  });

  describe('an answer that carried out an action', () => {
    const ACTED = [{ type: 'tool_call', toolName: 'create_issue', approved: true }];
    const WORDS =
      'This reply ran an action. Regenerating it could run that action again, so ask again instead.';
    const EARLIER = 'ffffffffffffffffffffffff';
    /** What the chat was asked: an earlier question, then the compared one. */
    let QUESTIONS = [
      { _id: EARLIER, seq: 1, content: 'Hi' },
      { _id: MSG, seq: 3, content: 'Create it' },
    ];
    /** The rows of each chat from the compared question on, which come after the 2 before it. */
    const rowsAre = (rows: Record<string, unknown[]>): void => {
      (fork.messagesUpTo as sinon.SinonStub).callsFake(async function* () {
        yield [{}, {}];
      });
      (repo.listMessages as sinon.SinonStub).callsFake(
        async (id: string, q: { orgId: string; skip: number; messageTypes?: string[]; afterSeq: number; maxSeq?: number }) => {
          expect(q.orgId).to.equal(ORG);
          if (q.messageTypes)
            return QUESTIONS.filter(({ seq }) => seq > q.afterSeq && seq <= (q.maxSeq ?? Infinity)).map((dto) => ({ dto }));
          return (q.skip === 2 ? (rows[id] ?? []) : []).map((dto) => ({ dto }));
        },
      );
    };
    const answer = (extra: object) => ({ messageType: 'bot_response', content: 'Done.', ...extra });
    const compare = (runJournal?: Parameters<typeof createCompareBranchHandler>[1]) =>
      call(createCompareBranchHandler(undefined, runJournal), { conversationId: PARENT }, { userMessageId: MSG });
    const choose = (choice: string, runJournal?: Parameters<typeof chooseCompare>[1]) =>
      call(chooseCompare(undefined, runJournal), { conversationId: PARENT }, { choice });

    it('is not asked of a second model, and nothing is deleted', async () => {
      rowsAre({ [PARENT]: [{ messageType: 'user_query', content: 'Create it' }, answer({ parts: ACTED })] });
      const out = await compare();
      expect(out.error).to.include({ statusCode: 400, message: WORDS });
      expect((fork.createCompareBranch as sinon.SinonStub).called).to.equal(false);
      expect((repo.discardBranches as sinon.SinonStub).called).to.equal(false);
    });

    it("keeps the second model from another try when its first one acted, but not for another question's branch", async () => {
      rowsAre({ [BRANCH]: [answer({ status: 'stopped', parts: ACTED })] });
      (repo.listBranches as sinon.SinonStub).resolves([branch()]);
      expect((await compare()).error).to.include({ statusCode: 400, message: WORDS });
      expect((repo.discardBranches as sinon.SinonStub).called).to.equal(false);

      const other = branch({ compareFromMessageId: EARLIER, metadata: { compareFromSeq: 1 } } as never);
      (repo.listBranches as sinon.SinonStub).callsFake(async () =>
        (fork.createCompareBranch as sinon.SinonStub).called ? [branch()] : [other],
      );
      expect((await compare()).status).to.equal(200);
    });

    it('still counts, and is still listed, after its question was written again further down', async () => {
      const before = QUESTIONS;
      QUESTIONS = [before[0]!, { _id: '555555555555555555555555', seq: 5, content: 'Create it' }];
      try {
        (repo.findMessage as sinon.SinonStub).resolves({ _id: '555555555555555555555555', messageType: 'user_query', seq: 5 });
        rowsAre({ [BRANCH]: [answer({ parts: ACTED })] });
        (repo.listBranches as sinon.SinonStub).resolves([branch()]);
        expect((await compare()).error).to.include({ statusCode: 400, message: WORDS });
        const listed = await call(listCompareBranches(), { conversationId: PARENT });
        expect(listed.body).to.deep.equal({
          branches: [{ branchConversationId: BRANCH, userMessageId: '555555555555555555555555' }],
        });
      } finally {
        QUESTIONS = before;
      }
    });

    it('is not asked of a second model when a branch that someone else started acted', async () => {
      rowsAre({ [BRANCH]: [answer({ parts: ACTED })] });
      (repo.listBranches as sinon.SinonStub).callsFake(async (_org: string, _chat: string, by?: string) =>
        by === undefined ? [branch({ userId: '666666666666666666666666' })] : [],
      );
      expect((await compare()).error).to.include({ statusCode: 400, message: WORDS });
      expect((fork.createCompareBranch as sinon.SinonStub).called).to.equal(false);
    });

    it('is seen in a branch that starts earlier in the turn than the question asked about', async () => {
      const before = QUESTIONS;
      QUESTIONS = [
        { _id: EARLIER, seq: 1, content: 'Create it' },
        { _id: MSG, seq: 3, content: 'User selections:\n1. "Where?" → Here' },
      ];
      try {
        const stored = [{ messageType: 'user_query' }, answer({ parts: ACTED }), { messageType: 'user_query' }, answer({})];
        rowsAre({});
        const asked = repo.listMessages!;
        repo.listMessages = sinon.stub().callsFake(async (id: string, q: { orgId: string; skip: number; messageTypes?: string[] }) =>
          id === BRANCH && !q.messageTypes ? stored.slice(q.skip).map((dto) => ({ dto })) : asked(id, q),
        );
        // The rows of the chat before a place, one for each.
        (fork.messagesUpTo as sinon.SinonStub).callsFake(async function* (_id: string, _org: string, lastSeq: number) {
          yield Array.from({ length: lastSeq }, () => ({}));
        });
        (repo.listBranches as sinon.SinonStub).resolves([
          branch({ compareFromMessageId: EARLIER, metadata: { compareFromSeq: 1 } } as never),
        ]);
        expect((await compare()).error).to.include({ statusCode: 400, message: WORDS });
        expect((fork.createCompareBranch as sinon.SinonStub).called).to.equal(false);
      } finally {
        QUESTIONS = before;
      }
    });

    describe('and the next question begins with the words of card answers', () => {
      const CARD = { messageType: 'bot_response', tools: [{ toolName: 'ask_user_question' }] };
      const CASES: [string, string, object, boolean][] = [
        ['typed after an ordinary reply, it is a question of its own', 'User selections: which are allowed?', {}, false],
        ['after a stored card, it answers the card', 'User selections: which are allowed?', CARD, true],
        ['written as the app writes answers, it stays one', 'User selections:\n1. "Where?" → Here', {}, true],
      ];
      for (const [what, content, reply, counts] of CASES) {
        it(what, async () => {
          // Oldest first: the compared question, its reply, the next question, its reply.
          const chat = [
            { _id: MSG, seq: 3, messageType: 'user_query', content: 'Create it' },
            { _id: EARLIER, seq: 4, ...answer(reply) },
            { _id: '555555555555555555555555', seq: 5, messageType: 'user_query', content },
          ];
          (repo.listBranches as sinon.SinonStub).resolves([branch()]);
          (repo.listMessages as sinon.SinonStub).callsFake(
            async (id: string, q: { orgId: string; messageTypes?: string[]; afterSeq?: number; maxSeq?: number; order?: string }) => {
              expect(q.orgId).to.equal(ORG);
              if (id === BRANCH) return [{ dto: answer({ parts: ACTED }) }];
              const rows = chat.filter(
                (row) =>
                  row.seq > (q.afterSeq ?? 0) &&
                  row.seq <= (q.maxSeq ?? Infinity) &&
                  (!q.messageTypes || q.messageTypes.includes(row.messageType)),
              );
              return (q.order === 'desc' ? rows.reverse() : rows).map((dto) => ({ dto }));
            },
          );
          const { compared } = await comparedAnswers(parent(), 6);
          expect(compared?.length ?? 0).to.equal(counts ? 1 : 0);
        });
      }
    });

    it('is removed only for another that acted too, whichever side it is on', async () => {
      const LOST = "The other answer ran an action, so it can't be removed. Keep that answer instead.";
      // left acted, right acted, the choice, whether it goes through
      const cases: [boolean, boolean, string, boolean][] = [
        [true, false, BRANCH, false],
        [true, false, 'primary', true],
        [false, true, 'primary', false],
        [false, true, BRANCH, true],
        [true, true, 'primary', true],
        [true, true, BRANCH, true],
        [false, false, 'primary', true],
        [false, false, BRANCH, true],
      ];
      for (const [left, right, kept, goes] of cases) {
        (repo.listBranches as sinon.SinonStub).resolves([branch()]);
        (repo.discardBranches as sinon.SinonStub).resetHistory();
        rowsAre({
          [PARENT]: [answer(left ? { parts: ACTED } : {})],
          [BRANCH]: [answer(right ? { parts: ACTED } : {})],
        });
        const out = await choose(kept);
        const label = JSON.stringify({ left, right, kept });
        expect((repo.discardBranches as sinon.SinonStub).called, label).to.equal(goes);
        if (goes) expect(out.status, label).to.equal(200);
        else expect(out.error, label).to.include({ statusCode: 400, message: LOST });
      }
    });

    const OTHER = '111111111111111111111111';
    const discarded = () => (repo.discardBranches as sinon.SinonStub).args.flatMap(([, , ids]) => ids as string[]);
    const heldAs = async (_scope: unknown, id: string) => ({ sessionId: id, runId: 'r', previousStatus: CONVERSATION_STATUS.COMPLETE });

    it('is seen when it acted right before the choice held it', async () => {
      (repo.listBranches as sinon.SinonStub).resolves([branch()]);
      rowsAre({ [PARENT]: [answer({})], [BRANCH]: [answer({})] });
      repo.reserveRun!.callsFake(async (scope: unknown, id: string) => {
        rowsAre({ [PARENT]: [answer({})], [BRANCH]: [answer({ parts: ACTED })] });
        return heldAs(scope, id);
      });
      expect((await choose('primary')).error?.statusCode).to.equal(400);
      expect(discarded()).to.deep.equal([]);
      expect(repo.releaseRun!.callCount).to.equal(1);
    });

    it('is not removed while it is still being written', async () => {
      (repo.listBranches as sinon.SinonStub).resolves([branch()]);
      rowsAre({ [PARENT]: [answer({})], [BRANCH]: [] });
      repo.reserveRun!.rejects(new ConflictError('already running'));
      const out = await choose('primary');
      expect(out.error?.statusCode).to.equal(409);
      expect(out.error?.message).to.include('still being answered');
      expect(discarded()).to.deep.equal([]);
    });

    it('is not removed as another answer to the same question', async () => {
      (repo.listBranches as sinon.SinonStub).resolves([branch(), branch({ _id: OTHER })]);
      repo.reserveRun!.callsFake(heldAs);
      rowsAre({ [PARENT]: [answer({})], [BRANCH]: [answer({})], [OTHER]: [answer({ parts: ACTED })] });
      expect((await choose(BRANCH)).error?.statusCode).to.equal(400);
      expect(discarded()).to.deep.equal([]);
      rowsAre({ [PARENT]: [answer({})], [BRANCH]: [answer({})], [OTHER]: [answer({})] });
      expect((await choose(BRANCH)).status).to.equal(200);
      expect(discarded()).to.have.members([BRANCH, OTHER]);
    });

    it('stays when it was left unchosen for more than a day, and so does one nobody can read the journal of', async () => {
      const old = (id: string) => branch({ _id: id, compareFromMessageId: 'ffffffffffffffffffffffff', metadata: { compareFromSeq: 1 } } as never);
      const [acted, unknown, idle] = [OTHER, '222222222222222222222222', '333333333333333333333333'].map(old);
      // Of another chat than the one asked about, so only the sweep comes to them.
      (repo.listBranches as sinon.SinonStub).callsFake(async (_org: string, chat: string) =>
        chat === PARENT ? [] : [acted, unknown, idle],
      );
      const elsewhere = '444444444444444444444444';
      (repo.listStaleBranches as sinon.SinonStub).resolves([acted, unknown, idle].map((b) => ({ ...b, compareOf: elsewhere })));
      (repo.findOwned as sinon.SinonStub).callsFake(async (_scope: unknown, id: string) => parent({ _id: id }));
      repo.reserveRun!.callsFake(heldAs);
      rowsAre({ [acted!._id]: [answer({ parts: ACTED })], [unknown!._id]: [answer({ runId: 'gone' })], [idle!._id]: [answer({})] });
      await compare(() => ({ hasRun: async () => true }) as never);
      expect(discarded()).to.include(idle!._id);
      expect(discarded()).to.not.include.members([acted!._id]);
      expect(discarded()).to.not.include.members([unknown!._id]);
    });

    for (const choice of [BRANCH, 'primary'])
      it(`stays, and does not stand in the way, when it is of an earlier question (${choice === BRANCH ? 'the other answer' : 'primary'} is kept)`, async () => {
        const earlier = branch({ _id: OTHER, compareFromMessageId: 'ffffffffffffffffffffffff', metadata: { compareFromSeq: 1 } } as never);
        (repo.listBranches as sinon.SinonStub).resolves([earlier, branch()]);
        repo.reserveRun!.callsFake(heldAs);
        rowsAre({ [PARENT]: [answer({})], [BRANCH]: [answer({})], [OTHER]: [answer({ parts: ACTED })] });
        expect((await choose(choice)).status).to.equal(200);
        expect(discarded()).to.deep.equal([BRANCH]);
        // One that did nothing goes.
        repo.discardBranches!.resetHistory();
        rowsAre({});
        expect((await choose(choice)).status).to.equal(200);
        expect(discarded()).to.have.members([OTHER, BRANCH]);
      });

    it('leaves the chat in the state of the answer it keeps, not in that of the hold', async () => {
      (repo.listBranches as sinon.SinonStub).resolves([branch({ status: CONVERSATION_STATUS.INPROGRESS })]);
      repo.reserveRun!.callsFake(heldAs);
      rowsAre({ [PARENT]: [answer({})], [BRANCH]: [answer({})] });
      expect((await choose(BRANCH)).status).to.equal(200);
      expect(repo.recordRunState!.firstCall.args[1]).to.include({ status: CONVERSATION_STATUS.COMPLETE });
    });

    it('is told by the journal of the run that wrote it, in its own organization, and refused when that cannot be read', async () => {
      (repo.listBranches as sinon.SinonStub).resolves([]);
      rowsAre({ [PARENT]: [answer({ runId: 'run-1' })] });
      const hasRun = async (orgId: string, runId: string) => orgId === ORG && runId === 'run-1';
      const unreadable = () => ({ hasRun });
      const journalOf = (effect: string) => () => ({
        hasRun,
        readRun: async (orgId: string, runId: string, after: number) =>
          orgId !== ORG || after > 0
            ? []
            : ([
                { type: 'run.admitted', runId, seq: 1, data: {} },
                { type: 'tool.intent', runId, seq: 2, data: { invocationId: 't1', effect } },
              ] as never),
      });
      expect((await compare(journalOf('write'))).error?.statusCode).to.equal(400);
      expect((await compare(unreadable)).error?.statusCode).to.equal(409);
      (repo.listBranches as sinon.SinonStub).resolves([branch()]);
      expect((await choose(BRANCH, journalOf('write'))).error?.statusCode).to.equal(400);
      expect((await choose(BRANCH, journalOf('read'))).status).to.equal(200);
      // Unreadable on the side that would go, then on the side that would stay.
      expect((await choose(BRANCH, unreadable)).error?.statusCode).to.equal(409);
      rowsAre({ [BRANCH]: [answer({ parts: ACTED })], [PARENT]: [answer({ runId: 'run-1' })] });
      expect((await choose('primary', unreadable)).error?.statusCode).to.equal(409);
      // An answer of the chat loop names a run the harness never had: its own steps decide.
      rowsAre({ [PARENT]: [answer({ runId: 'loop-run' })], [BRANCH]: [answer({ runId: 'loop-run' })] });
      expect((await choose('primary', unreadable)).status).to.equal(200);
    });
  });

  it('says the other answer is still running when its reserve conflicts', async () => {
    (repo.listBranches as sinon.SinonStub).resolves([branch()]);
    (repo.reserveRun as sinon.SinonStub).rejects(
      new ConflictError('already running'),
    );
    const out = await call(
      chooseCompare(),
      { conversationId: PARENT },
      { choice: BRANCH },
    );
    expect(out.error?.name).to.equal('ConflictError');
    expect(out.error?.message).to.include('still being answered');
  });

  it('purges branch artifacts before delete, and still continues when a blob is gone', async () => {
    (repo.listBranches as sinon.SinonStub).resolves([branch()]);
    const remove = sinon.stub().rejects(new Error('already gone'));
    const next = sinon.stub();
    await asAccount(ORG, USER, 'test', () =>
      purgeBranchArtifacts({
        copier: () => ({} as never),
        remove,
        removeOne: sinon.stub().resolves(),
      })(
        {
          user: me,
          params: { conversationId: PARENT },
        } as never,
        {} as never,
        next,
      ),
    );
    expect(next.calledOnce).to.equal(true);
    expect(next.firstCall.args[0]).to.equal(undefined);

    const skipped = sinon.stub();
    await asAccount(ORG, USER, 'test', () =>
      purgeBranchArtifacts({
        copier: () => ({} as never),
        remove: sinon.stub().resolves(),
        removeOne: sinon.stub().resolves(),
      })(
        { user: me, params: { conversationId: 'not-an-id' } } as never,
        {} as never,
        skipped,
      ),
    );
    expect((repo.listBranches as sinon.SinonStub).calledOnce).to.equal(true);
    expect(skipped.calledOnce).to.equal(true);
  });

  describe('a chat others can read or write in', () => {
    const OTHER = '999999999999999999999999';
    const artifacts = () => ({
      copier: () => ({} as never),
      remove: sinon.stub().resolves(),
      removeOne: sinon.stub().resolves(),
    });

    for (const [label, shared] of [
      ['shared with someone', { sharedWith: [{ userId: OTHER, accessLevel: 'read' }] }],
      ['open to its project', { projectId: 'ffffffffffffffffffffffff', projectVisibility: 'project' }],
    ] as const) {
      it(`refuses a branch in a chat ${label}`, async () => {
        (repo.findOwned as sinon.SinonStub).resolves(parent(shared as never));
        const out = await call(
          createCompareBranchHandler(artifacts()),
          { conversationId: PARENT },
          { userMessageId: MSG },
        );
        expect(out.error?.statusCode).to.equal(400);
        expect((fork.createCompareBranch as sinon.SinonStub).called).to.equal(false);
        expect((repo.discardBranches as sinon.SinonStub).called).to.equal(false);
      });

      it(`refuses to choose a branch in a chat ${label}, and still lets its owner discard theirs`, async () => {
        (repo.findOwned as sinon.SinonStub).resolves(parent(shared as never));
        (repo.listBranches as sinon.SinonStub).resolves([branch()]);
        const out = await call(chooseCompare(artifacts()), { conversationId: PARENT }, { choice: BRANCH });
        expect(out.error?.statusCode).to.equal(400);
        expect((fork.replaceTurnWithBranch as sinon.SinonStub).called).to.equal(false);
        const discarded = await call(chooseCompare(artifacts()), { conversationId: PARENT }, { choice: 'primary' });
        expect(discarded.status).to.equal(200);
      });
    }

    it("refuses to choose, before copying anything, when a row from the compared question on is someone else's", async () => {
      // Shared once and unshared since: the later turn is still the other person's.
      (repo.listBranches as sinon.SinonStub).resolves([branch()]);
      (repo.listMessages as sinon.SinonStub).callsFake(async (_id: string, opts: { skip?: number }) =>
        (opts.skip ?? 0) >= 2
          ? [
              { dto: { _id: 'q-mine', messageType: 'user_query', content: 'Mine', authorUserId: USER } },
              { dto: { _id: 'q-theirs', messageType: 'user_query', content: 'Theirs', authorUserId: OTHER } },
              { dto: { _id: 'a-theirs', messageType: 'bot_response', content: 'For them', requestedBy: OTHER } },
            ]
          : [],
      );
      const out = await call(chooseCompare(artifacts()), { conversationId: PARENT }, { choice: BRANCH });
      expect(out.error?.statusCode).to.equal(409);
      expect((fork.copyBranchTurnArtifacts as sinon.SinonStub).called).to.equal(false);
      expect((fork.replaceTurnWithBranch as sinon.SinonStub).called).to.equal(false);
    });
  });

  it('forwards a listBranches failure from the purge guard', async () => {
    const boom = new Error('mongo down');
    (repo.listBranches as sinon.SinonStub).rejects(boom);
    const next = sinon.stub();
    await asAccount(ORG, USER, 'test', () =>
      purgeBranchArtifacts({
        copier: () => ({} as never),
        remove: sinon.stub().resolves(),
        removeOne: sinon.stub().resolves(),
      })(
        { user: me, params: { conversationId: PARENT } } as never,
        {} as never,
        next,
      ),
    );
    expect(next.calledOnceWithExactly(boom)).to.equal(true);
  });
});
