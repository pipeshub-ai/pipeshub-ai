import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { registerUpstreams } from '../../../../../../src/libs/http/upstream-call';
import { getConversationRepository, setConversationRepository } from '../../../../../../src/libs/repositories/conversation';
import { SharedCitationService } from '../../../../../../src/modules/agent-harness/application/shared-citations';
import { answersShownTo } from '../../../../../../src/modules/enterprise_search/adapters/shown-answers';
import {
  configureVisibility,
  readerView,
  resetVisibility,
} from '../../../../../../src/modules/enterprise_search/services/conversation/privacy/visibility';
import { accessCheckBreakers } from '../../../../../../src/modules/enterprise_search/utils/access-check-breaker';
import {
  configureHeldSources,
  historyForModel,
  newReadable,
  redactMessagesFor,
  sourcesGivenBy,
  viewerOf,
  withMemoryWord,
} from '../../../../../../src/modules/enterprise_search/utils/viewer-redaction';
import { CopyUncheckedError } from '../../../../../../src/modules/agent-harness/domain/errors';
import { sourceMessages } from '../../../../../../src/libs/repositories/agent-harness/session-forks/mongo';
import { detachCopiedRuns } from '../../../../../../src/modules/enterprise_search/utils/copied-runs';
import { senderHistoryCheck } from '../../../../../../src/modules/enterprise_search/utils/own-answers';
import { redactRunConversationFor } from '../../../../../../src/modules/enterprise_search/utils/utils';
import { registerAppUpstreams } from '../../../../../../src/modules/tokens_manager/config/config';
import { listsAllGiven } from '../../../../../../src/modules/agent-harness/domain/sources-given';
import { ExecutionService } from '../../../../../../src/modules/agent-harness/application/execution-service';
import { MemoryHolderFixture } from '../../../../agent-harness/support/memory-holders';
import { FakeAIBackend } from '../../../controller/chat-test-harness';
import { answersWithoutLabels } from '../../../helpers/unlabelled-store';

/**
 * Another person's answer whose stored label names memories: each must be the reader's, or learned in a chat they may
 * open from sources they may open. The words are those of any other hidden answer.
 */

const ORG = 'aaaaaaaaaaaaaaaaaaaaaaaa';
const CHAT = 'bbbbbbbbbbbbbbbbbbbbbbbb';
const DANA = 'd00000000000000000000001';
const CAROL = 'c00000000000000000000002';
const SAID = 'Your launch moved to March.';
const appConfig = { aiBackend: 'http://ai.test', iamBackend: 'http://iam.test', jwtSecret: 'test-jwt-secret', scopedJwtSecret: 'test-scoped-secret' } as never;

type Fields = Record<string, unknown>;
const none = { recordIds: [], complete: true };
const indexed = (recordId: string) => ({ kind: 'indexed' as const, recordId });
const naming = (...memories: string[]) => ({ complete: true, sources: [], ...(memories.length > 0 && { memories }) });

/** As this build stores it for a run given no answer that a memory may be behind. */
const toldNone = { ...none, memories: false };

describe("another person's answer whose label names memories", () => {
  let rows: Array<Fields & { _id: string; seq: number }>;
  let world: MemoryHolderFixture;
  let labelReads: number;
  let recordsStall = false;
  /** The person the record check is asked about may open every record, as an asker can what they picked. */
  let opensAll = false;
  let recordChecks = 0;
  let isDown: boolean;
  /** The runs whose own journal says a memory reached them, and those it was asked of. */
  let given: Set<string>;
  let asked: string[];

  const add = (messageType: string, over: Fields): void => {
    const seq = rows.length + 1;
    rows.push({ _id: String(seq).padStart(24, '0'), sessionId: CHAT, orgId: ORG, seq, messageType, content: 'a question', citations: [], parts: [], requestedBy: DANA, createdAt: new Date(seq * 1000), ...over });
  };
  /** One turn of a durable run; `label` is stored with it and only a read that asks for labels gets it. */
  const turn = (label: unknown, over: Fields = {}): void => {
    add('user_query', {});
    add('bot_response', { content: SAID, runId: `run-${String(rows.length)}`, label, sourcesRead: { ...none, callsCounted: true, memories: true }, sourcesGiven: none, ...over });
  };
  const withoutLabel = <R extends Fields>(row: R): R => {
    const copy = structuredClone(row);
    delete copy.label;
    return copy;
  };
  const read = async (userId: string, page = rows): Promise<Fields[]> =>
    ((await readerView(viewerOf(userId, ORG) as never, { _id: CHAT, orgId: ORG, userId: DANA, sharedWith: [{ userId: CAROL }] } as never, page.map(withoutLabel) as never, { ownerId: DANA })).rows as unknown as Fields[])
      .filter((r) => r.messageType === 'bot_response');
  const reasons = (answers: Fields[]): string[] => answers.map((r) => (r.answerHidden as { reason: string } | undefined)?.reason ?? 'open');
  /** The last answer as Carol gets it, wherever she or a model of hers is given it; every place says the same. */
  const last = async (): Promise<string> => {
    const whole = await read(CAROL);
    const said = reasons(whole).at(-1) ?? 'none';
    const isOpen = said === 'open';
    if (!isOpen) expect(JSON.stringify(whole.at(-1))).to.not.match(/launch|memor/i);
    expect(reasons(await read(CAROL, rows.slice(-2))).at(-1), 'the newest page').to.equal(said);
    const id = rows.at(-1)?._id ?? '';
    expect((await answersShownTo(() => appConfig)({ orgId: ORG, sessionId: CHAT, actorId: CAROL })).shown.has(id), 'in a copy').to.equal(isOpen);
    const next = await historyForModel(appConfig, viewerOf(CAROL, ORG), rows.map(withoutLabel) as never, undefined, { agentKey: undefined, ownerId: DANA });
    expect((next.at(-1) as unknown as Fields).content, "her next turn's model").to.equal(isOpen ? SAID : '');
    return said;
  };

  beforeEach(async () => {
    rows = [];
    labelReads = 0;
    isDown = false;
    recordsStall = false;
    opensAll = false;
    recordChecks = 0;
    world = new MemoryHolderFixture();
    await world.keep(ORG, 'm-private', DANA, 'dana-private');
    await world.keep(ORG, 'm-settings', DANA, null);
    await world.keep(ORG, 'm-here', DANA, CHAT);
    await world.keep(ORG, 'm-carols', CAROL, 'carol-private');
    await world.keep(ORG, 'm-open-file', DANA, CHAT, { complete: true, sources: [indexed('rec-open')] });
    await world.keep(ORG, 'm-closed-file', DANA, CHAT, { complete: true, sources: [indexed('rec-closed')] });
    await world.keep(ORG, 'm-carries', DANA, CHAT, naming('m-private'));
    await world.keep(ORG, 'm-unknown', DANA, CHAT, { complete: false, sources: [] });
    await world.keep(ORG, 'm-leaves-out', DANA, CHAT, undefined, { unnamedReads: true });
    await world.keep(ORG, 'm-does-not-say', DANA, CHAT, undefined, {});
    await world.keep(ORG, 'm-carols-unsaid', CAROL, 'carol-private', undefined, {});
    const service = new SharedCitationService(null, undefined, world.access);
    given = new Set();
    asked = [];
    configureHeldSources(
      (reader, ids, deadline) => service.heldSources(reader, ids, deadline),
      async (_orgId, runId) => {
        asked.push(runId);
        if (isDown) throw new Error('journal down');
        return given.has(runId);
      },
    );
    accessCheckBreakers.reset();
    resetVisibility();
    configureVisibility({ appConfig: () => appConfig });
    registerAppUpstreams(appConfig);
    const backend = new FakeAIBackend();
    backend.install();
    backend.replyWith(/\/api\/v1\/chat\/records\/access$/, ({ body }) => {
      recordChecks += 1;
      return isDown
        ? { status: 503, body: {} }
        : { status: 200, body: { accessible: (body.recordIds as string[]).filter((id) => opensAll || id === 'rec-open'), deleted: [], published: [], accessibleUrls: [], unmatchedUrls: [] }, ...(recordsStall && { delayMs: Infinity }) };
    });
    setConversationRepository({
      findHarnessSession: async () => ({ session: { userId: DANA, initiator: DANA, isShared: true, sharedWith: [{ userId: CAROL }] }, sessionType: 'chat', nextSeq: 999 }),
      listMessages: async (_id: string, q: { maxSeq?: number; afterSeq?: number; order?: string; limit?: number; withLabels?: boolean; messageTypes?: string[] }) => {
        if (q.withLabels === true) labelReads += 1;
        const kept = rows.filter((r) => r.seq <= (q.maxSeq ?? Infinity) && r.seq > (q.afterSeq ?? 0) && (q.messageTypes?.includes(r.messageType as string) ?? true));
        return (q.order === 'desc' ? kept.reverse() : kept).slice(0, q.limit ?? 9999).map((dto) => ({ dto: q.withLabels === true ? structuredClone(dto) : withoutLabel(dto) }));
      },
      listMessageLabels: async () => new Map(),
      listLabelledAnswers: answersWithoutLabels,
      listRedactedRecordIds: async () => [],
      sourcesReadOf: async () => new Map(),
    } as never);
  });
  afterEach(() => {
    setConversationRepository();
    configureHeldSources(undefined);
    registerUpstreams({});
    resetVisibility();
    sinon.restore();
  });

  const CASES: Array<[string, unknown, string]> = [
    ['learned in a private chat of its asker', naming('m-private'), 'no_access'],
    ['kept in no chat', naming('m-settings'), 'no_access'],
    ['deleted since', naming('m-gone'), 'no_access'],
    ['learned from a closed file', naming('m-closed-file'), 'no_access'],
    ['that carries one from a private chat', naming('m-carries'), 'no_access'],
    ['whose own sources are not known', naming('m-unknown'), 'no_access'],
    ['whose label leaves out a read', naming('m-leaves-out'), 'no_access'],
    ["whose label doesn't say whether it leaves out a read", naming('m-does-not-say'), 'no_access'],
    ["the reader's own, whose label leaves out a read", naming('m-carols-unsaid'), 'open'],
    ['of which only one is closed', naming('m-here', 'm-private'), 'no_access'],
    ['its label cannot name', { complete: false, sources: [] }, 'no_access'],
    ['learned in the chat being read', naming('m-here'), 'open'],
    ["the reader's own", naming('m-carols'), 'open'],
    ['learned from an open file', naming('m-open-file'), 'open'],
  ];
  for (const [what, label, shown] of CASES)
    it(`${shown === 'open' ? 'is shown' : 'is hidden from another reader'}: a memory ${what}`, async () => {
      turn(label);
      expect(await last()).to.equal(shown);
      expect(reasons(await read(DANA)), 'its asker').to.deep.equal(['open']);
      // As an earlier release stored it: only the label says so.
      if (label !== CASES.find(([about]) => about === 'its label cannot name')?.[1]) {
        Object.assign(rows.at(-1) as Fields, { sourcesRead: none, sourcesGiven: undefined });
        expect(await last(), 'without lists').to.equal(shown);
        // Its lists were kept, but don't say that a memory reached it.
        Object.assign(rows.at(-1) as Fields, { sourcesGiven: none });
        expect(await last(), 'with lists that do not say so').to.equal(shown);
      }
    });

  it('opens once the reader may open the chat it was learned in', async () => {
    turn(naming('m-private'));
    world.opens(CAROL, 'dana-private');
    expect(await last()).to.equal('open');
  });

  it('what follows a hidden one is hidden with it', async () => {
    turn(naming('m-private'));
    turn(naming(), { sourcesRead: none, sourcesGiven: { ...none, memories: true } });
    expect(reasons(await read(CAROL))).to.deep.equal(['no_access', 'no_access']);
    expect(reasons(await read(DANA))).to.deep.equal(['open', 'open']);
  });

  it('while the memories or their files cannot be checked it is unconfirmed', async () => {
    turn(naming('m-here'));
    world.failing = true;
    expect(await last()).to.equal('access_check_unavailable');
    world.failing = false;
    rows = [];
    turn(naming('m-open-file'));
    isDown = true;
    expect(await last()).to.equal('access_check_unavailable');
  });

  it('learned from a live item, which no record check decides, it is unconfirmed; closed beside a source the reader may not have', async () => {
    const live = { kind: 'live' as const, connector: 'JIRA', externalRecordId: 'PROJ-1' };
    await world.keep(ORG, 'm-live', DANA, CHAT, { complete: true, sources: [live] });
    await world.keep(ORG, 'm-live-open', DANA, CHAT, { complete: true, sources: [live, indexed('rec-open')] });
    await world.keep(ORG, 'm-live-closed', DANA, CHAT, { complete: true, sources: [live, indexed('rec-closed')] });
    for (const [memories, said] of [
      [['m-live'], 'access_check_unavailable'],
      [['m-live-open'], 'access_check_unavailable'],
      [['m-live-closed'], 'no_access'],
      [['m-live', 'm-private'], 'no_access'],
    ] as const) {
      rows = [];
      turn(naming(...memories));
      expect(await last(), memories.join()).to.equal(said);
      expect(reasons(await read(DANA)), 'its asker').to.deep.equal(['open']);
    }
  });

  it('unconfirmed over a live item it stays so; over a check that got no answer it may still be shown', async () => {
    await world.keep(ORG, 'm-live', DANA, CHAT, { complete: true, sources: [{ kind: 'live', connector: 'JIRA', externalRecordId: 'PROJ-1' }] });
    /** Whether the last answer, unconfirmed in one read of the chat, is one no later read makes clearer. */
    const isFinal = async (label: unknown): Promise<boolean> => {
      rows = [];
      turn(label);
      const known = newReadable();
      const out = await redactMessagesFor(appConfig, viewerOf(CAROL, ORG), rows.map(withoutLabel) as never[], () => DANA, { sessionId: CHAT, known });
      expect(reasons((out as unknown as Fields[]).slice(-1))).to.deep.equal(['access_check_unavailable']);
      return known.unconfirmable?.has(String(rows.at(-1)?._id)) === true;
    };
    expect(await isFinal(naming('m-live')), 'a live item').to.equal(true);
    world.failing = true;
    expect(await isFinal(naming('m-here')), 'the memories').to.equal(false);
    world.failing = false;
    isDown = true;
    expect(await isFinal(naming('m-open-file')), 'their files').to.equal(false);
  });

  it('is unconfirmed, not closed, when it carries others too deep to follow', async () => {
    await world.keep(ORG, 'deep-0', DANA, CHAT);
    for (let i = 1; i <= 3; i += 1) await world.keep(ORG, `deep-${String(i)}`, DANA, CHAT, naming(`deep-${String(i - 1)}`));
    turn(naming('deep-3'));
    expect(await last(), 'four').to.equal('open');
    await world.keep(ORG, 'deep-4', DANA, CHAT, naming('deep-3'));
    rows = [];
    turn(naming('deep-4'));
    expect(await last(), 'five').to.equal('access_check_unavailable');
  });

  for (const [what, label] of [
    ['its label', naming('m-here')],
    ["its run's journal", undefined],
    ['its memories', naming('m-here')],
  ] as const)
    it(`is unconfirmed once the read's deadline has passed waiting for ${what}, and nothing more is asked`, async () => {
      const lists = label === undefined ? { sourcesRead: none, sourcesGiven: undefined } : {};
      turn(label, lists);
      const never = new Promise<never>(() => undefined);
      let calls = 0;
      const hang = async (): Promise<never> => {
        calls += 1;
        return never;
      };
      if (what === 'its label') Object.assign(getConversationRepository(), { listMessages: hang });
      configureHeldSources(hang, hang);
      const page = [{ ...rows.at(-1), _id: 'a'.repeat(24), sessionId: 'another-chat' }, ...rows].map((r) => withoutLabel(r as Fields));
      const known = { ...newReadable(), deadline: Date.now() + 500 };
      const started = Date.now();
      const out = await redactMessagesFor(appConfig, viewerOf(CAROL, ORG), page as never[], () => DANA, { sessionId: CHAT, known });
      expect(Date.now() - started, 'the wait').to.be.lessThan(4_000);
      expect(reasons((out as unknown as Fields[]).filter((r) => r.messageType === 'bot_response'))).to.deep.equal(['access_check_unavailable', 'access_check_unavailable']);
      expect(calls, 'asked once, not for the other chat too').to.equal(1);
    });

  for (const what of ['the memories it carries', 'the chats they were learned in'] as const)
    it(`asks no further for ${what} once the read's deadline has passed`, async () => {
      // Three carried in turn, each learned in a chat of its own.
      for (let i = 0; i < 3; i += 1) {
        await world.keep(ORG, `far-${String(i)}`, DANA, `far-chat-${String(i)}`, naming(...(i > 0 ? [`far-${String(i - 1)}`] : [])));
        world.opens(CAROL, `far-chat-${String(i)}`);
      }
      turn(naming('far-2'));
      const slow = { ...world.access };
      const byIds = sinon.spy(async (orgId: string, ids: readonly string[]) => {
        if (what === 'the memories it carries') await late();
        return world.access.memories.byIds(orgId, ids);
      });
      const opens = sinon.spy(async (scope: never) => {
        await late();
        return world.access.sessions.findStreamAccess(scope);
      });
      const deadline = Date.now() + 200;
      const late = () => new Promise<void>((done) => { setTimeout(done, deadline + 50 - Date.now()); });
      Object.assign(slow, { memories: { byIds }, sessions: { findStreamAccess: opens } });
      let ended: Promise<unknown> | undefined;
      const service = new SharedCitationService(null, undefined, slow);
      configureHeldSources((reader, ids, until) => {
        const held = service.heldSources(reader, ids, until);
        ended = held.catch(() => undefined);
        return held;
      });
      const out = await redactMessagesFor(appConfig, viewerOf(CAROL, ORG), rows.map(withoutLabel) as never[], () => DANA, { sessionId: CHAT, known: { ...newReadable(), deadline } });
      expect(reasons((out as unknown as Fields[]).slice(-1))).to.deep.equal(['access_check_unavailable']);
      await ended;
      expect([byIds.callCount, opens.callCount]).to.deep.equal(what === 'the memories it carries' ? [1, 0] : [3, 1]);
    });

  it('the check of the records its memories came from gets what the memories left of the time, not all of it again', async () => {
    turn(naming('m-open-file'));
    recordsStall = true;
    const service = new SharedCitationService(null, undefined, world.access);
    configureHeldSources(async (reader, ids, deadline) => {
      await new Promise((done) => { setTimeout(done, 1500); });
      return service.heldSources(reader, ids, deadline);
    });
    const started = Date.now();
    const out = await redactMessagesFor(appConfig, viewerOf(CAROL, ORG), rows.map(withoutLabel) as never[], () => DANA, { sessionId: CHAT, timeoutMs: 2000 });
    expect(reasons((out as unknown as Fields[]).slice(-1))).to.deep.equal(['access_check_unavailable']);
    expect(Date.now() - started).to.be.within(1900, 3000);
  });

  for (const [what, verdict, reason] of [
    ['open', { asked: ['i:rec-open'], ids: ['rec-open'] }, 'open'],
    ['closed', { asked: ['i:rec-open'], ids: [] }, 'no_longer_accessible'],
    ['not checked', { asked: [], ids: [] }, 'access_check_unavailable'],
  ] as const)
    it(`when the memories took all the time, only what the read already knows of their records counts: ${what}`, async () => {
      turn(naming('m-open-file'));
      const service = new SharedCitationService(null, undefined, world.access);
      configureHeldSources(async (reader, ids, deadline) => {
        const held = await service.heldSources(reader, ids, deadline);
        // Answers in the very moment the time is up.
        while (Date.now() < deadline);
        return held;
      });
      const known = { ...newReadable(), asked: new Set<string>(verdict.asked), ids: new Set<string>(verdict.ids) };
      const out = await redactMessagesFor(appConfig, viewerOf(CAROL, ORG), rows.map(withoutLabel) as never[], () => DANA, { sessionId: CHAT, timeoutMs: 300, known });
      expect(reasons((out as unknown as Fields[]).slice(-1))).to.deep.equal([reason]);
      expect(recordChecks, 'no request').to.equal(0);
      expect([...known.asked, ...(known.unsettled ?? []), ...(known.unconfirmable ?? [])], 'nothing is marked').to.deep.equal([...verdict.asked]);
    });

  describe('kept before a label or a list named memories, so only its run can tell', () => {
    const old = (label: unknown): void => turn(label, { sourcesRead: none, sourcesGiven: undefined });
    for (const [what, label] of [['whole', naming()], ['not whole', { complete: false, sources: [] }], ['absent', undefined]] as const)
      it(`its label ${what}: hidden when a memory reached the run, shown when none did`, async () => {
        old(label);
        expect(await last()).to.equal('open');
        given.add(String(rows.at(-1)?.runId));
        expect(await last()).to.equal('no_access');
        expect(reasons(await read(DANA)), 'its asker').to.deep.equal(['open']);
        isDown = true;
        expect(await last()).to.equal('access_check_unavailable');
      });

    it("a run whose journal can't be read leaves its answer unconfirmed, and what was given its text; none before it", async () => {
      old(naming());
      old(naming());
      const down = String(rows.at(-1)?.runId);
      // Given it as well, for all its lists say: they are as old.
      old(naming());
      turn(naming('m-here'), { sourcesGiven: toldNone });
      turn(naming('m-private'), { sourcesGiven: toldNone });
      // One whose lists were kept says itself what it was given.
      turn(naming(), { sourcesGiven: { ...none, memories: true } });
      const service = new SharedCitationService(null, undefined, world.access);
      configureHeldSources(
        (reader, ids, deadline) => service.heldSources(reader, ids, deadline),
        async (_orgId, runId) => {
          if (runId === down) throw new Error('journal down');
          return false;
        },
      );
      const byRows = (await redactMessagesFor(appConfig, viewerOf(CAROL, ORG), rows.map(withoutLabel) as never[], () => DANA, { sessionId: CHAT })) as unknown as Fields[];
      const verdicts = reasons(byRows.filter((r) => r.messageType === 'bot_response'));
      expect(verdicts).to.deep.equal(['open', 'access_check_unavailable', 'access_check_unavailable', 'open', 'no_longer_accessible', 'no_longer_accessible']);
      // The page also holds back an answer that comes after one it can't confirm.
      expect(reasons(await read(CAROL))).to.deep.equal(['open', 'access_check_unavailable', 'access_check_unavailable', 'access_check_unavailable', 'no_access', 'no_access']);
    });

    describe('an answer that may repeat one a memory reached, whose own run was given none', () => {
      /** The answers Carol gets, each `true` where shown: on the page, in a run's last frame, and for her own next run. */
      const FIRST: Array<[string, () => void]> = [
        ['kept no list of what it was given', () => old(naming())],
        [
          'kept both lists, without a word of memories',
          () => turn({ complete: false, sources: [] }, { sourcesRead: none }),
        ],
      ];
      const shownTo = async (userId = CAROL): Promise<boolean[]> => {
        const page = reasons(await read(userId)).map(
          (reason) => reason === 'open',
        );
        const frame = (
          await redactRunConversationFor(
            appConfig,
            viewerOf(userId, ORG),
            {
              _id: CHAT,
              initiator: DANA,
              sharedWith: [{ userId: CAROL }],
              messages: rows.map(withoutLabel),
            } as never,
            { citationsDecided: false, checkFailed: false },
          )
        ).messages as Fields[];
        expect(
          frame
            .filter((r) => r.messageType === 'bot_response')
            .map((r) => r.answerHidden === undefined),
          'the last frame',
        ).to.deep.equal(page);
        // A page that begins at any of them says the same: those before it are read beside it.
        for (let from = 2; from < rows.length; from += 2) {
          const of = rows.slice(from);
          expect(
            reasons(await read(userId, of)).map((reason) => reason === 'open'),
            `a page from ${String(from)}`,
          ).to.deep.equal(page.slice(from / 2));
          const part = (
            await redactRunConversationFor(
              appConfig,
              viewerOf(userId, ORG),
              {
                _id: CHAT,
                initiator: DANA,
                sharedWith: [{ userId: CAROL }],
                messages: of.map(withoutLabel),
              } as never,
              { citationsDecided: false, checkFailed: false },
            )
          ).messages as Fields[];
          expect(
            part
              .filter((r) => r.messageType === 'bot_response')
              .map((r) => r.answerHidden === undefined),
            `a frame from ${String(from)}`,
          ).to.deep.equal(page.slice(from / 2));
        }
        return page;
      };
      /** The same of what Carol's own next run is given. */
      const givenToHerRun = async (): Promise<unknown[]> => {
        const runs = (await senderHistoryCheck(() => appConfig)({ orgId: ORG, actorId: CAROL, sessionId: CHAT } as never))?.shownRuns;
        return rows.filter((r) => r.messageType === 'bot_response').map((r) => runs?.includes(r.runId as string));
      };
      const SHAPES: Array<[string, Fields]> = [
        ['keeps no list of what it was given', { sourcesRead: none, sourcesGiven: undefined }],
        ['keeps both lists, without a word of memories', { sourcesRead: none, sourcesGiven: none }],
        ['read no memory, and keeps no list of what it was given', { sourcesRead: { ...none, memories: false }, sourcesGiven: undefined }],
        ['names a run of the ordinary chat', { sourcesRead: none, sourcesGiven: undefined, label: undefined }],
        ['names no run, as the ordinary chat stored it', { sourcesRead: none, sourcesGiven: undefined, label: undefined, runId: undefined }],
      ];
      for (const [first, before] of FIRST)
        for (const [what, over] of SHAPES) {
          it(`${what}: hidden with one that ${first}, and shown where no memory reached that one`, async () => {
            before();
            turn(naming(), over);
            const isRun = rows.at(-1)?.runId !== undefined;
            expect(await last(), 'no memory').to.equal('open');
            expect(await shownTo(), 'no memory').to.deep.equal([true, true]);
            if (isRun)
              expect(await givenToHerRun(), 'no memory').to.deep.equal([
                true,
                true,
              ]);
            given.add(String(rows[1]?.runId));
            expect(await last()).to.equal('no_access');
            expect(await shownTo()).to.deep.equal([false, false]);
            expect(await givenToHerRun()).to.deep.equal([false, false]);
            expect(await shownTo(DANA), 'its asker').to.deep.equal([
              true,
              true,
            ]);
          });
        }

      it("the asker's own next question gets both answers, and says that a memory may be behind them", async () => {
        old(naming());
        turn(naming(), { sourcesRead: none });
        given.add(String(rows[1]?.runId));
        const own = await senderHistoryCheck(() => appConfig)({ orgId: ORG, actorId: DANA, sessionId: CHAT } as never);
        expect(own).to.not.have.any.keys('leftOut', 'history');
        expect(own?.given.memories).to.equal(true);
        const model = await historyForModel(appConfig, viewerOf(DANA, ORG), rows.map(withoutLabel) as never, undefined, { agentKey: undefined, ownerId: DANA });
        expect((model as unknown as Fields[]).filter((r) => r.messageType === 'bot_response').map((r) => r.content)).to.deep.equal([SAID, SAID]);
      });

      it('ends with an answer whose lists say it was given neither: one old answer closes no chat for good', async () => {
        turn({ complete: false, sources: [] }, { sourcesRead: none });
        turn(naming(), { sourcesRead: none });
        turn(naming(), {
          sourcesRead: { ...none, memories: false },
          sourcesGiven: toldNone,
        });
        given.add(String(rows[1]?.runId));
        expect(await shownTo()).to.deep.equal([false, false, true]);
        expect(await givenToHerRun()).to.deep.equal([false, false, true]);
        expect(await last()).to.equal('open');
        turn(naming('m-here'), { sourcesGiven: toldNone });
        // One that names a memory of its own stays with the hidden ones before it, as on the page.
        expect(await givenToHerRun()).to.deep.equal([false, false, true, false]);
        expect(await shownTo()).to.deep.equal([false, false, true, false]);
        // One that was given their text says so, whatever memories its label names beside.
        turn(naming('m-here'), { sourcesGiven: { ...none, memories: true } });
        expect(await givenToHerRun()).to.deep.equal([false, false, true, false, false]);
        // After an answer that keeps no list of what it was given, all that follows stays back, as on the page before.
        delete rows[1]?.sourcesGiven;
        expect(await givenToHerRun()).to.deep.equal([false, false, false, false, false]);
        expect(await shownTo()).to.deep.equal([false, false, false, false, false]);
      });

      describe('and an answer made from the text of that one alone', () => {
        const saidOf = async (told: Fields[]): Promise<unknown> =>
          (await sourcesGivenBy(viewerOf(DANA, ORG), rows, told)).memories;
        for (const [what, over] of SHAPES)
          it(`says that a memory may be behind it: one that ${what}`, async () => {
            old(naming());
            turn(naming(), over);
            const repeat = rows.slice(2);
            expect(await saidOf(repeat), 'no memory').to.equal(false);
            given.add(String(rows[1]?.runId));
            expect(await saidOf(repeat)).to.equal(true);
            given.clear();
            isDown = true;
            expect(await saidOf(repeat), 'not to be told').to.equal(true);
          });

        it('says nothing of one whose lists say it was given no such answer, and asks no run for it', async () => {
          old(naming());
          turn(naming(), {
            sourcesRead: { ...none, memories: false },
            sourcesGiven: toldNone,
          });
          given.add(String(rows[1]?.runId));
          expect(await saidOf(rows.slice(2))).to.equal(false);
          expect(asked).to.deep.equal([]);
        });

        it("so it is hidden from the others where its asker's history left the first one out", async () => {
          const citing = (recordId: string): Fields => ({
            citations: [
              {
                citationId: recordId,
                citationData: {
                  _id: recordId,
                  chunkIndex: 1,
                  metadata: { recordId },
                },
              },
            ],
            sourcesRead: { recordIds: [recordId], complete: true },
          });
          turn(
            { complete: true, sources: [indexed('rec-closed')] },
            { ...citing('rec-closed'), sourcesGiven: undefined },
          );
          turn(
            { complete: true, sources: [indexed('rec-open')] },
            { ...citing('rec-open'), sourcesGiven: undefined },
          );
          given.add(String(rows[1]?.runId));
          const model = (await historyForModel(
            appConfig,
            viewerOf(DANA, ORG),
            rows.map(withoutLabel) as never,
            undefined,
            { agentKey: undefined, ownerId: DANA },
          )) as unknown as Fields[];
          expect(
            model
              .filter((r) => r.messageType === 'bot_response')
              .map((r) => r.content),
          ).to.deep.equal(['', SAID]);
          const sourcesGiven = await sourcesGivenBy(
            viewerOf(DANA, ORG),
            rows,
            model as never,
          );
          expect(sourcesGiven.memories).to.equal(true);
          turn(naming(), {
            sourcesRead: { ...none, memories: false },
            sourcesGiven,
          });
          expect((await shownTo()).at(-1)).to.equal(false);
          expect((await givenToHerRun()).at(-1)).to.equal(false);
        });
      });

      it('an answer given one that kept no list of its own says it names all only by a whole label, and tells of memories by its run', async () => {
        for (const [label, isWhole] of [
          [naming(), true],
          [{ complete: false, sources: [] }, false],
        ] as const) {
          rows = [];
          given.clear();
          old(label);
          const saidNow = async (): Promise<unknown[]> => {
            const said = await sourcesGivenBy(viewerOf(DANA, ORG), rows, rows);
            return [listsAllGiven(said), said.memories, said.memoriesNamed];
          };
          expect(await saidNow()).to.deep.equal([isWhole, false, undefined]);
          given.add(String(rows[1]?.runId));
          expect((await saidNow()).slice(1)).to.deep.equal([true, undefined]);
        }
      });

      describe('whatever else hides the first one, or became of it', () => {
        const run = { ...none, memories: false };
        /** Each: what became of the first answer, which a memory reached, before the later ones came. */
        const BECAME: Array<[string, () => void]> = [
          [
            "its question picked a source the reader can't open",
            () => {
              Object.assign(rows[0] as Fields, {
                appliedFilters: {
                  apps: [{ id: 'rec-closed', name: 'x' }],
                  kb: [],
                },
              });
            },
          ],
          [
            "its question holds a file the reader can't open",
            () => {
              Object.assign(rows[0] as Fields, {
                attachments: [{ recordId: 'rec-closed' }],
              });
            },
          ],
          [
            'its text went with a deleted record',
            () => {
              Object.assign(rows[1] as Fields, {
                content: '',
                sourceRemoved: true,
              });
            },
          ],
        ];
        const ownNext = async () =>
          (await senderHistoryCheck(() => appConfig)({
            orgId: ORG,
            actorId: DANA,
            sessionId: CHAT,
          } as never)) as unknown as { given: Fields; withheld?: unknown };
        for (const [what, become] of BECAME)
          it(`${what}: an old answer after it stays from the others, its asker keeps both, and a new one opens again`, async () => {
            // Kept with both lists: after one without, the page holds back all that follows, as it did before.
            turn({ complete: false, sources: [] }, { sourcesRead: none });
            turn(naming(), { sourcesRead: none });
            become();
            given.add(String(rows[1]?.runId));
            const asOthers = async (): Promise<unknown[]> => [
              (await givenToHerRun()).at(-1),
              (await shownTo()).at(-1),
            ];
            expect(await givenToHerRun()).to.deep.equal([false, false]);
            expect(await asOthers()).to.deep.equal([false, false]);
            opensAll = true;
            expect((await shownTo(DANA)).at(-1), 'its asker').to.equal(true);
            const own = await ownNext();
            expect(own.withheld, 'its asker').to.equal(undefined);
            expect(own.given.memories).to.equal(true);
            opensAll = false;
            // One given nothing of them.
            turn(naming(), { sourcesRead: run, sourcesGiven: toldNone });
            expect(await asOthers()).to.deep.equal([true, true]);
            // Its asker's next answer, stored with what that check says.
            turn(naming(), { sourcesRead: run, sourcesGiven: own.given });
            expect(await asOthers()).to.deep.equal([false, false]);
          });

        it('a run whose turn started before its list told of memories, and ended after, leaves it open', async () => {
          old(naming());
          turn(naming(), { sourcesRead: run, sourcesGiven: none });
          expect(await givenToHerRun()).to.deep.equal([true, true]);
          given.add(String(rows[1]?.runId));
          expect(await givenToHerRun()).to.deep.equal([false, false]);
          expect(await shownTo()).to.deep.equal([false, false]);
          expect(await shownTo(DANA), 'its asker').to.deep.equal([true, true]);
          const own = await ownNext();
          expect(own.withheld).to.equal(undefined);
          expect(own.given.memories).to.equal(true);
          expect(own.given.memoriesNamed).to.equal(undefined);
        });

        it('a named memory open to the reader covers no unnamed one, also once the answer it came with is gone', async () => {
          // As main stores it too: that one came, or that it can't say.
          const both = {
            sourcesRead: { ...none, memories: true },
            sourcesGiven: { ...none, memories: true },
          };
          old(naming());
          turn(naming('m-here'), both);
          given.add(String(rows[1]?.runId));
          expect(await givenToHerRun()).to.deep.equal([false, false]);
          expect(await shownTo(DANA), 'its asker').to.deep.equal([true, true]);
          expect((await ownNext()).withheld).to.equal(undefined);
          rows = rows.slice(2);
          expect(await givenToHerRun()).to.deep.equal([false]);
          expect(await last()).to.equal('no_access');
          expect(reasons(await read(DANA)), 'its asker').to.deep.equal([
            'open',
          ]);
          // Where every one of them is named, the names decide.
          Object.assign(rows[1] as Fields, {
            sourcesGiven: { ...both.sourcesGiven, memoriesNamed: true },
          });
          expect(await givenToHerRun()).to.deep.equal([true]);
          expect(await last()).to.equal('open');
        });

        it('the next answer says so where the labels name every memory that came', async () => {
          turn(naming('m-here'), { sourcesGiven: toldNone });
          expect((await ownNext()).given).to.deep.include({
            memories: true,
            memoriesNamed: true,
          });
          old(naming());
          given.add(String(rows.at(-1)?.runId));
          const both = (await ownNext()).given;
          expect(both.memories).to.equal(true);
          expect(both.memoriesNamed).to.equal(undefined);
        });
      });

      it('one that lies before everything a page reads back: the page confirms no old answer after it, and a new list still says so', async () => {
        const ordinary = { sourcesRead: { ...none, memories: false }, sourcesGiven: toldNone };
        old(naming());
        given.add(String(rows[1]?.runId));
        for (let i = 0; i < 1000; i += 1) turn(naming(), ordinary);
        turn(naming(), { sourcesRead: none, sourcesGiven: undefined });
        const page = await read(CAROL, rows.slice(-20));
        expect(reasons(page).at(-1)).to.not.equal('open');
        const own = await senderHistoryCheck(() => appConfig)({ orgId: ORG, actorId: DANA, sessionId: CHAT } as never);
        expect(own?.given.memories).to.equal(true);
        expect(own?.given.memoriesNamed).to.equal(undefined);
      });

      it('hides nothing of a chat that no memory reached, of whatever age and in whatever order', async () => {
        const shapes = [...SHAPES, ...SHAPES.slice().reverse()];
        for (const [, over] of shapes) turn(naming(), over);
        for (const [, before] of FIRST) before();
        turn({ complete: false, sources: [] }, { sourcesRead: none });
        const page = await shownTo();
        expect(page.length).to.equal(13);
        expect(page.filter((isShown) => !isShown).length).to.equal(0);
      });

      it('an ordinary chat, which no run was given a memory in, is judged as if there were none, and asks nothing', async () => {
        for (const [sourcesRead, sourcesGiven] of [[none, undefined], [undefined, undefined], [none, none]])
          turn(undefined, { runId: undefined, sourcesRead, sourcesGiven });
        expect(await shownTo()).to.deep.equal([true, true, true]);
        // Without the harness nobody could tell of a memory either.
        configureHeldSources(undefined);
        expect(await shownTo()).to.deep.equal([true, true, true]);
        expect(asked).to.deep.equal([]);
        expect((await sourcesGivenBy(viewerOf(DANA, ORG), rows, rows)).memories).to.equal(false);
      });

      it('a list of what it was given that cannot be read, or was cut, says nothing of memories', async () => {
        for (const sourcesGiven of [
          { recordIds: 'x', complete: true, memories: false },
          { recordIds: [], complete: false, memories: false },
          { ...none, readCut: true, memories: false },
        ]) {
          rows = [];
          old(naming());
          turn(naming(), {
            sourcesRead: { ...none, memories: false },
            sourcesGiven,
          });
          given = new Set([String(rows[1]?.runId)]);
          expect(
            (await givenToHerRun()).at(-1),
            JSON.stringify(sourcesGiven),
          ).to.equal(false);
          expect(await last()).to.not.equal('open');
        }
      });

      it('unconfirmed only while the run of the one before cannot be asked', async () => {
        old(naming());
        turn(naming(), { sourcesRead: none });
        isDown = true;
        expect(await last()).to.equal('access_check_unavailable');
        isDown = false;
        expect(await last()).to.equal('open');
      });

      it("the reader's own answer before it, which a memory of theirs reached, hides nothing", async () => {
        old(naming());
        rows.forEach((r) => Object.assign(r, { requestedBy: CAROL, senderId: CAROL }));
        given.add(String(rows[1]?.runId));
        turn(naming(), { sourcesRead: none });
        expect(reasons(await read(CAROL))).to.deep.equal(['open', 'open']);
      });
    });

    for (const [what, label] of [['not whole', { complete: false, sources: [] }], ['not to be read', { sources: 'x' }], ['whole', naming()]] as const)
      it(`one that names no run, with a label ${what}, is hidden: nothing else can tell`, async () => {
        // Only a copy leaves its run behind; without the mark the row is one no writer makes.
        for (const copied of what === 'whole' ? [true] : [true, undefined]) {
          turn(label, { runId: undefined, copied, sourcesRead: undefined, sourcesGiven: undefined });
          const [shown] = await redactMessagesFor(appConfig, viewerOf(CAROL, ORG), [structuredClone(rows.at(-1))] as never[], () => DANA, { sessionId: CHAT });
          expect((shown as Fields | undefined)?.answerHidden, `copied: ${String(copied)}`).to.not.equal(undefined);
          if (copied) expect(await last()).to.not.equal('open');
        }
      });

    it("an ordinary chat's answer, which names a run too and was given no memory, stays open to the others", async () => {
      const runs = Object.assign(Object.create(ExecutionService.prototype), { store: { get: async () => null }, runEvents: async () => [] }) as ExecutionService;
      configureHeldSources(undefined, (orgId, runId) => runs.memoryReached(orgId, runId));
      turn(undefined, { sourcesRead: undefined, sourcesGiven: undefined });
      expect(await last()).to.equal('open');
    });

    it('an answer as release 1.3.0 stored it, with no list, no label and no run, stays open and asks nothing', async () => {
      turn(undefined, { runId: undefined, sourcesRead: undefined, sourcesGiven: undefined });
      expect(await last()).to.equal('open');
      expect(asked).to.deep.equal([]);
    });

    it("the next answer, given its text, says a memory reached it; also when that can't be told", async () => {
      old(naming());
      const saidOf = async (): Promise<unknown> =>
        (await sourcesGivenBy(viewerOf(DANA, ORG), rows, rows)).memories;
      expect(await saidOf()).to.equal(false);
      given.add(String(rows.at(-1)?.runId));
      expect(await saidOf()).to.equal(true);
      given.clear();
      isDown = true;
      expect(await saidOf()).to.equal(true);
    });

    it("the next answer waits for the runs no longer than its caller's deadline: a memory may have reached what isn't told by then", async () => {
      for (let i = 0; i < 12; i += 1) old(naming());
      let calls = 0;
      configureHeldSources(undefined, () => {
        calls += 1;
        return new Promise<never>(() => undefined);
      });
      const started = Date.now();
      const said = await sourcesGivenBy(viewerOf(DANA, ORG), rows, rows, { deadline: started + 300 });
      expect(Date.now() - started, 'the wait').to.be.lessThan(3_000);
      expect(said.memories).to.equal(true);
      expect(calls, 'the first eight, and none past the deadline').to.equal(8);
    });

    it('the next answer waits for the runs a bounded time where its caller names none', async () => {
      old(naming());
      configureHeldSources(undefined, () => new Promise<never>(() => undefined));
      const clock = sinon.useFakeTimers({ now: Date.now() });
      const said = sourcesGivenBy(viewerOf(DANA, ORG), rows, rows);
      await clock.tickAsync(5_000);
      expect((await said).memories).to.equal(true);
    });

    describe("a run that can't say what it read, and so keeps no list of it", () => {
      const failed = { messageType: 'error', parts: [{ type: 'text', content: SAID }], sourcesRead: undefined, sourcesGiven: none };
      const seenBy = async (userId: string): Promise<string> => {
        const [shown] = (await redactMessagesFor(appConfig, viewerOf(userId, ORG), [withoutLabel(rows.at(-1) as Fields)] as never[], () => DANA, { sessionId: CHAT })) as unknown as Fields[];
        if (shown?.answerHidden !== undefined) expect(JSON.stringify(shown)).to.not.match(/launch|memor/i);
        return (shown?.answerHidden as { reason: string } | undefined)?.reason ?? 'open';
      };

      it('its answer is never shown to another reader, and stays open to its asker', async () => {
        for (const reached of [true, false]) {
          turn({ complete: false, sources: [] }, { sourcesRead: undefined });
          if (reached) given.add(String(rows.at(-1)?.runId));
          expect(await last()).to.not.equal('open');
          expect(reasons(await read(DANA)).at(-1), 'its asker').to.equal('open');
        }
      });

      it('what its failure kept is told by its journal; unconfirmed while that is down', async () => {
        turn({ complete: false, sources: [] }, failed);
        expect(await seenBy(CAROL)).to.equal('open');
        given.add(String(rows.at(-1)?.runId));
        expect(await seenBy(CAROL)).to.equal('no_longer_accessible');
        expect(await seenBy(DANA), 'its asker').to.equal('open');
        isDown = true;
        expect(await seenBy(CAROL)).to.equal('access_check_unavailable');
      });

      it('a copy of its failure, which names no run to ask, is hidden from others; a bare error is not', async () => {
        turn(undefined, { ...failed, runId: undefined, copied: true });
        expect(await seenBy(CAROL)).to.equal('no_longer_accessible');
        expect(await seenBy(DANA), 'its owner').to.equal('open');
        turn(undefined, { ...failed, runId: undefined, copied: true, content: 'Something went wrong.', parts: [] });
        expect(await seenBy(CAROL)).to.equal('open');
      });

      it('tells the next answer, given its text', async () => {
        turn({ complete: false, sources: [] }, { sourcesRead: undefined });
        const saidOf = async (): Promise<unknown> =>
          (await sourcesGivenBy(viewerOf(DANA, ORG), rows, rows)).memories;
        expect(await saidOf()).to.equal(false);
        given.add(String(rows.at(-1)?.runId));
        expect(await saidOf()).to.equal(true);
      });
    });

    it('is asked of no run whose lists were kept, where they or its label say that none did', async () => {
      turn(naming(), { sourcesRead: none });
      turn({ complete: false, sources: [] }, { sourcesRead: { ...none, memories: false } });
      expect(await last()).to.equal('open');
      expect(asked).to.deep.equal([]);
    });

    it("with both lists, but no word of a memory and a label that isn't whole: its run tells", async () => {
      turn({ complete: false, sources: [] }, { sourcesRead: none });
      const toldNext = async (): Promise<unknown> => (await sourcesGivenBy(viewerOf(DANA, ORG), rows, rows)).memories;
      expect(await last()).to.equal('open');
      expect(await toldNext()).to.equal(false);
      given.add(String(rows.at(-1)?.runId));
      expect(await last()).to.equal('no_access');
      expect(await toldNext()).to.equal(true);
      isDown = true;
      expect(await last()).to.equal('access_check_unavailable');
    });

    it("a copy that kept its lists, but no word of a memory, is hidden while its label isn't whole, and tells the next answer", async () => {
      const incomplete = { complete: false, sources: [] };
      const toldNext = async (): Promise<unknown> => (await sourcesGivenBy(viewerOf(DANA, ORG), rows, rows)).memories;
      for (const [label, over, shown] of [
        [incomplete, {}, 'no_access'],
        // As a build between 1.3.0 and this one copied it.
        [undefined, {}, 'no_access'],
        // A label from before labels named memories says nothing of one.
        [naming(), { sourcesGiven: undefined }, 'sources_not_known'],
        [incomplete, { sourcesRead: { ...none, memories: false } }, 'open'],
        [naming(), {}, 'open'],
      ] as const) {
        rows = [];
        turn(label, { runId: undefined, copied: true, sourcesRead: none, ...over });
        expect(await last(), JSON.stringify([label, over])).to.equal(shown);
        expect(reasons(await read(DANA)), 'its owner').to.deep.equal(['open']);
        expect(await toldNext(), JSON.stringify([label, over])).to.equal(
          shown !== 'open',
        );
      }
      expect(asked).to.deep.equal([]);
    });

    describe('when its chat is copied, and the copy is shared', () => {
      const incomplete = { complete: false, sources: [] };
      /** The last answer as the copy of its chat keeps it, read there by another person. */
      const inCopy = async (label: unknown, over: Fields): Promise<string> => {
        rows = [];
        turn(label, { sourcesRead: none, ...over });
        rows = (await withMemoryWord(ORG, rows)).map((row) => detachCopiedRuns(row as never) as typeof row);
        expect(reasons(await read(DANA)), 'its owner').to.deep.equal(['open']);
        return last();
      };

      it("an ordinary chat's answer is still read by the others, whether or not it names a run", async () => {
        for (const over of [{ runId: undefined }, { runId: 'ordinary' }])
          expect(await inCopy(undefined, over), JSON.stringify(over)).to.equal('open');
        // One that keeps no list of what it was given is unconfirmed in a copy, whatever its memories.
        expect(await inCopy(undefined, { runId: undefined, sourcesGiven: undefined })).to.equal('sources_not_known');
      });

      it("a harness run's answer stays hidden, and so does one nothing tells of", async () => {
        given.add('remembered');
        for (const [label, over] of [
          [incomplete, {}],
          [undefined, { runId: 'remembered' }],
          [undefined, { runId: undefined, copied: true }],
          [undefined, { runId: undefined, sourcesGiven: { ...none, memories: true } }],
        ] as const)
          expect(await inCopy(label, over), JSON.stringify([label, over])).to.equal('no_access');
      });

      it('an ordinary answer after one a memory reached is not said to be without, nor in a later batch of the copy', async () => {
        const harness = {
          messageType: 'bot_response',
          runId: 'remembered',
          label: naming(),
          sourcesRead: none,
        };
        const ordinary = { messageType: 'bot_response', sourcesRead: none };
        const word = { ...ordinary, sourcesRead: { ...none, memories: false } };
        expect(
          await withMemoryWord(ORG, [ordinary, harness, ordinary]),
        ).to.deep.equal([word, harness, word]);
        given.add('remembered');
        expect(
          await withMemoryWord(ORG, [ordinary, harness, ordinary]),
        ).to.deep.equal([word, harness, ordinary]);
        const so = {};
        await withMemoryWord(ORG, [harness], so);
        expect(await withMemoryWord(ORG, [ordinary], so)).to.deep.equal([
          ordinary,
        ]);
        // Without an ordinary answer after it, one whose run can't be asked keeps no chat from being copied.
        isDown = true;
        expect(await withMemoryWord(ORG, [harness])).to.deep.equal([harness]);
        expect(
          await withMemoryWord(ORG, [harness, ordinary]).catch(
            (e: unknown) => e,
          ),
        ).to.be.instanceOf(CopyUncheckedError);
      });

      it("no copy is made while a run can't be asked, and one is as soon as it can", async () => {
        const old = { messageType: 'bot_response', runId: 'ordinary', sourcesRead: none };
        isDown = true;
        const refused = await withMemoryWord(ORG, [old]).catch((e: unknown) => e);
        expect(refused).to.be.instanceOf(CopyUncheckedError);
        expect((await sourceMessages(ORG, [old], [])).unchecked).to.equal(true);
        isDown = false;
        expect(await withMemoryWord(ORG, [old])).to.deep.equal([{ ...old, sourcesRead: { ...none, memories: false } }]);
        expect((await sourceMessages(ORG, [old], [])).unchecked).to.equal(undefined);
      });

      it('"continue privately" keeps the same word, from either store', async () => {
        const { messages: [ordinary, harness] } = await sourceMessages(ORG, [
          { messageType: 'bot_response', sourcesRead: none },
          { messageType: 'bot_response', sourcesRead: none, runId: 'run-1', label: incomplete },
        ], []);
        expect(ordinary?.fields).to.deep.include({ sourcesRead: { ...none, memories: false } });
        expect(harness?.fields).to.deep.include({ sourcesRead: none });
      });
    });

    it('a copy that kept its lists is judged by its label, and shown where that names no memory', async () => {
      turn(naming('m-private'), { runId: undefined, copied: true, sourcesRead: none });
      expect(await last()).to.equal('no_access');
      turn(naming(), { runId: undefined, copied: true, sourcesRead: none });
      expect(await last()).to.equal('open');
    });
  });

  it('a page of 50 answers costs one read of labels, one of memories and one per chat they were learned in', async () => {
    const memories: string[] = [];
    for (let i = 0; i < 20; i += 1) {
      memories.push(`m-${String(i)}`);
      await world.keep(ORG, `m-${String(i)}`, DANA, `other-${String(i % 5)}`);
      world.opens(CAROL, `other-${String(i % 5)}`);
    }
    for (let i = 0; i < 50; i += 1) turn(naming(...memories));
    const byIds = sinon.spy(world.access.memories, 'byIds');
    expect(reasons(await read(CAROL)).every((r) => r === 'open')).to.equal(true);
    expect([labelReads, byIds.callCount, world.sessionReads.length]).to.deep.equal([1, 1, 5]);
  });

  it('answers no memory reached cost nothing more', async () => {
    for (let i = 0; i < 3; i += 1) turn(naming(), { sourcesRead: { ...none, memories: false } });
    expect(reasons(await read(CAROL))).to.deep.equal(['open', 'open', 'open']);
    expect([labelReads, world.sessionReads.length]).to.deep.equal([0, 0]);
  });
});
