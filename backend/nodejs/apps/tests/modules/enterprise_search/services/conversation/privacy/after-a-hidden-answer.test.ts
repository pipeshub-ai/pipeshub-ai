import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { runWithRequestContext, setContextIdentity, setContextKnowledgeLimit } from '../../../../../../src/libs/context/request-context';
import { formatUntrustedThreadContextQuery } from '../../../../../../src/integrations/slack-bot/src/helpers';
import { registerUpstreams } from '../../../../../../src/libs/http/upstream-call';
import { setConversationRepository } from '../../../../../../src/libs/repositories/conversation';
import { withSourcesLeft } from '../../../../../../src/modules/agent-harness/domain/sources-given';
import { answersShownTo } from '../../../../../../src/modules/enterprise_search/adapters/shown-answers';
import {
  configureVisibility,
  readerView,
  resetVisibility,
} from '../../../../../../src/modules/enterprise_search/services/conversation/privacy/visibility';
import { accessCheckBreakers } from '../../../../../../src/modules/enterprise_search/utils/access-check-breaker';
import { senderHistoryCheck } from '../../../../../../src/modules/enterprise_search/utils/own-answers';
import { configureHeldSources, sourcesGivenBy, viewerOf } from '../../../../../../src/modules/enterprise_search/utils/viewer-redaction';
import { registerAppUpstreams } from '../../../../../../src/modules/tokens_manager/config/config';
import { FakeAIBackend } from '../../../controller/chat-test-harness';
import { answersWithoutLabels } from '../../../helpers/unlabelled-store';

/**
 * Another person's answer that comes after one hidden from the reader. Its run may have been given the hidden answer, so
 * it is judged by the list of what it was given. The list speaks of sources only: where the earlier answer is hidden for
 * another reason, or anything between them says no list, the later answer is hidden with it.
 */

const ORG = 'aaaaaaaaaaaaaaaaaaaaaaaa';
const CHAT = 'bbbbbbbbbbbbbbbbbbbbbbbb';
const DANA = 'd00000000000000000000001';
const CAROL = 'c00000000000000000000002';
const OPEN = 'rec-open';
const CLOSED = 'rec-closed';
const appConfig = {
  aiBackend: 'http://ai.test',
  iamBackend: 'http://iam.test',
  jwtSecret: 'test-jwt-secret',
  scopedJwtSecret: 'test-scoped-secret',
} as never;

type Fields = Record<string, unknown>;
type Row = Fields & { _id: string; seq: number; messageType: string };
const cite = (recordId: string) => ({
  citationId: `c-${recordId}`,
  citationData: { _id: `c-${recordId}`, chunkIndex: 1, metadata: { recordId } },
});
const list = (...recordIds: string[]) => ({ recordIds, complete: true });
const step = (toolName: string) => ({ type: 'tool_call', toolCallId: 't', toolName, args: '{}', status: 'completed' });

/** How each loop stores an answer whose own sources are all named. */
const LOOPS = {
  /** A durable run given its chat's earlier turns: its label is stored unknown for them. */
  'the harness on': (recordIds: string[]): Fields => ({
    runId: 'run-1',
    label: { complete: false, sources: [] },
    sourcesRead: { ...list(...recordIds), callsCounted: true },
  }),
  'the harness off': (recordIds: string[]): Fields => ({ sourcesRead: list(...recordIds) }),
};

for (const [loop, stored] of Object.entries(LOOPS)) {
  describe(`an answer after one hidden from its reader, with ${loop}`, () => {
    let rows: Row[];
    let opens: Record<string, string[]>;
    let deleted: string[];
    /** The deleted records whose removal is through. */
    let removed: string[];
    let silent: string[];

    const add = (messageType: string, over: Fields = {}): void => {
      const seq = rows.length + 1;
      rows.push({
        _id: String(seq).padStart(24, '0'),
        sessionId: CHAT,
        orgId: ORG,
        seq,
        messageType,
        content: `row ${String(seq)}`,
        citations: [],
        parts: [],
        requestedBy: DANA,
        createdAt: new Date(seq * 1000),
        ...over,
      });
    };
    const ask = (over: Fields = {}): void => add('user_query', over);
    const say = (read: string[], given: unknown, over: Fields = {}): void =>
      add('bot_response', { ...stored(read), citations: read.map(cite), sourcesGiven: given, ...over });
    /** A first turn from the closed file, as its answer is stored now; `over` changes that answer. */
    const closedTurn = (over: Fields = {}): void => {
      ask();
      say([CLOSED], list(), over);
    };

    let owner: string;
    /** Set for a chat its reader reads through a project, with no share of their own. */
    let project: Fields | undefined;
    let agent: Fields;
    const read = async (userId: string, page: Row[] = rows): Promise<Fields[]> =>
      (
        await readerView(
          viewerOf(userId, ORG) as never,
          { _id: CHAT, orgId: ORG, userId: owner, sharedWith: [DANA, CAROL].map((id) => ({ userId: id })), ...project, ...agent } as never,
          structuredClone(page),
          { ownerId: owner },
        )
      ).rows as unknown as Fields[];
    const reasonOf = (row: Fields | undefined): string =>
      (row?.answerHidden as { reason: string } | undefined)?.reason ?? 'open';
    const answers = async (userId: string): Promise<string[]> =>
      (await read(userId)).filter((r) => r.messageType === 'bot_response').map(reasonOf);
    /** The last answer as Carol reads it: on one page with the rest, and alone with its question on the newest page. */
    const last = async (): Promise<string> => {
      const whole = reasonOf((await read(CAROL)).at(-1));
      expect(reasonOf((await read(CAROL, rows.slice(-2))).at(-1)), 'on a page of its own').to.equal(whole);
      // A copy takes what the page shows.
      const { shown } = await answersShownTo(() => appConfig)({ orgId: ORG, sessionId: CHAT, actorId: CAROL });
      expect(shown.has(rows.at(-1)?._id ?? ''), 'in a copy').to.equal(whole === 'open');
      return whole;
    };

    beforeEach(() => {
      rows = [];
      owner = DANA;
      project = undefined;
      agent = {};
      deleted = [];
      removed = [];
      silent = [];
      opens = { [DANA]: [OPEN, CLOSED], [CAROL]: [OPEN] };
      accessCheckBreakers.reset();
      resetVisibility();
      configureVisibility({ appConfig: () => appConfig });
      // No memory reached a run here: what the runs' journals say of answers whose lists don't.
      configureHeldSources(undefined, async () => false);
      registerAppUpstreams(appConfig);
      const backend = new FakeAIBackend();
      backend.install();
      backend.replyWith(/\/api\/v1\/chat\/records\/access$/, ({ body, headers }) => {
        const sent = headers as Record<string, string | undefined>;
        const token = sent.authorization ?? sent.Authorization ?? '';
        const claims = JSON.parse(Buffer.from(token.split('.')[1] ?? '', 'base64url').toString() || '{}') as { userId?: string };
        const asked = body.recordIds as string[];
        if (asked.some((id) => silent.includes(id))) return { status: 503, body: {} };
        return {
          status: 200,
          body: {
            accessible: asked.filter((id) => !deleted.includes(id) && opens[claims.userId ?? '']?.includes(id)),
            deleted: asked.filter((id) => deleted.includes(id)),
            published: [],
            accessibleUrls: [],
            unmatchedUrls: [],
          },
        };
      });
      setConversationRepository({
        findById: async (_id: string) => ({ _id, orgId: ORG, userId: owner }),
        findHarnessSession: async () => ({
          session: { userId: owner, initiator: owner, isShared: true, sharedWith: [{ userId: CAROL }], ...project, ...agent },
          sessionType: 'chat',
          nextSeq: 99,
        }),
        listMessages: async (_id: string, q: { maxSeq?: number; order?: string; limit?: number }) => {
          const upTo = rows.filter((r) => r.seq <= (q.maxSeq ?? Infinity));
          return (q.order === 'desc' ? upTo.reverse() : upTo).slice(0, q.limit ?? 999).map((dto) => ({ dto: structuredClone(dto) }));
        },
        listMessageLabels: async () => new Map(),
        listLabelledAnswers: answersWithoutLabels,
        listRedactedRecordIds: async (_org: string, ids: string[]) => ids.filter((id) => removed.includes(id)),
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

    describe('beside answers from before the lists, and ones that were cut short', () => {
      const text = { type: 'text', content: 'So.' };
      /** As they were stored before runs were named, with nothing of an answer. */
      const NOTHING: Array<[string, () => void]> = [
        ['a failure', () => add('error', { content: 'Please try again' })],
        ['an answer stopped before it wrote anything', () => add('bot_response', { content: '', status: 'stopped' })],
      ];
      /** What the next answer is stored with: its asker lost the closed file, so its run was not given that answer. */
      const given = (): Promise<unknown> => {
        const told = rows.map((r) => (r.citations as Array<{ citationId: string }>).some((c) => c.citationId === `c-${CLOSED}`) ? { ...r, content: '', answerHidden: { reason: 'no_longer_accessible' } } : r);
        return sourcesGivenBy(viewerOf(DANA, ORG), rows as never, told as never, { ownerId: DANA });
      };
      const next = async (): Promise<string> => {
        ask();
        say([], await given());
        return last();
      };

      for (const [what, leave] of NOTHING)
        it(`${what} from before the lists counts for nothing before the hidden answer, and closes what follows after it`, async () => {
          ask();
          leave();
          closedTurn();
          expect(await next()).to.equal('open');
          ask();
          leave();
          expect(await given()).to.include({ complete: true }).and.not.have.property('readCut');
          expect(await next()).to.equal('no_access');
        });

      it('a failed or a stopped answer goes by its lists on either side of the hidden one, and closes without them', async () => {
        const read = { ...list(), callsCounted: true };
        for (const [type, over] of [['error', {}], ['bot_response', { status: 'stopped', parts: [text] }]] as Array<[string, Fields]>) {
          for (const [lists, expected] of [
            [{ sourcesRead: read, sourcesGiven: list() }, 'open'],
            [{ sourcesRead: { ...read, complete: false }, sourcesGiven: list() }, 'sources_not_known'],
            [{ sourcesRead: list(), sourcesGiven: list() }, 'sources_not_known'],
            // Its label can't say what it read: only a finished answer's lists speak for it then.
            [{ sourcesRead: read, sourcesGiven: list(), label: { complete: false, sources: [] } }, 'sources_not_known'],
          ] as Array<[Fields, string]>) {
            for (const first of [true, false]) {
              rows = [];
              if (!first) closedTurn();
              ask();
              add(type, { runId: 'run-9', ...over, ...lists });
              if (first) closedTurn();
              const why = JSON.stringify([type, lists, first]);
              const seen = await next();
              if (expected === 'open') expect(seen, why).to.equal('open');
              else expect(seen, why).to.not.equal('open');
            }
          }
        }
      });

      it('an answer given the text of an older one is no way past a hidden answer', async () => {
        const older = (recordId: string): void => {
          ask();
          add('bot_response', { citations: [cite(recordId)], parts: [step('knowledgegraph__search'), text] });
        };
        older(OPEN);
        expect(await given()).to.include({ olderText: true });
        expect(await next()).to.equal('open');
        closedTurn();
        expect(await next()).to.not.equal('open');
        // Also where it says that this is all that is missing.
        rows = [];
        closedTurn();
        ask();
        say([], { ...list(OPEN), readCut: true, olderText: true });
        expect(await last()).to.not.equal('open');
        // The older answer is the hidden one: it doesn't say what it was given.
        rows = [];
        older(CLOSED);
        ask();
        say([], list());
        expect(await last()).to.equal('no_access');
      });
    });

    describe('opens where its list names all it was given and the reader opens all of that', () => {
      it('one that read nothing and one from another open file, for the asker too', async () => {
        closedTurn();
        ask();
        say([], list());
        expect(await last()).to.equal('open');
        ask();
        say([OPEN], list());
        expect(await last()).to.equal('open');
        expect(await answers(CAROL)).to.deep.equal(['no_access', 'open', 'open']);
        opens[DANA] = [OPEN];
        expect(await answers(DANA)).to.deep.equal(['no_longer_accessible', 'open', 'open']);
      });

      it('after the file was deleted too', async () => {
        closedTurn();
        ask();
        say([OPEN], list());
        deleted = [CLOSED];
        expect(await answers(CAROL)).to.deep.equal(['no_access', 'open']);
        expect((await answers(DANA)).at(-1)).to.equal('open');
      });

      it('for who came to the chat only after the file was deleted and all of it was asked, through a project', async () => {
        closedTurn();
        for (const from of [[], [OPEN], []]) {
          ask();
          say(from, list());
        }
        deleted = [CLOSED];
        project = { projectId: 'cccccccccccccccccccccccc', projectVisibility: 'project', sharedWith: [], isShared: false };
        expect(await answers(CAROL)).to.deep.equal(['no_access', 'open', 'open', 'open']);
        expect(await last()).to.equal('open');
      });

      it('after a collection its question picked was deleted: a new question, one that picks another, and the next', async () => {
        const pick = (id: string): Fields => ({ appliedFilters: { kb: [{ id, name: id, mentioned: false }] } });
        opens = { [DANA]: [OPEN, CLOSED, 'kb-x', 'kb-y'], [CAROL]: [OPEN, 'kb-y'] };
        ask(pick('kb-x'));
        say([CLOSED], list());
        deleted = ['kb-x', CLOSED];
        for (const [from, over] of [[[], {}], [[OPEN], pick('kb-y')], [[], {}]] as Array<[string[], Fields]>) {
          ask(over);
          say(from, list());
          expect(await last()).to.equal('open');
        }
        expect(await answers(CAROL)).to.deep.equal(['no_access', 'open', 'open', 'open']);
        // Still picked, it closes what is asked with it.
        ask(pick('kb-x'));
        say([], list());
        expect(await last()).to.equal('no_access');
      });

      it('and follows the reader: closed with a file it was given, open again with it', async () => {
        closedTurn();
        ask();
        say([], list(CLOSED));
        for (const [may, expected] of [
          [[OPEN], 'no_access'],
          [[OPEN, CLOSED], 'open'],
          [[OPEN], 'no_access'],
        ] as const) {
          opens[CAROL] = [...may];
          expect(await last(), may.join()).to.equal(expected);
        }
      });

      it('for whoever the chat was handed to as well, and for nobody else sooner', async () => {
        closedTurn();
        ask();
        say([], list(CLOSED));
        ask();
        say([OPEN], list());
        owner = CAROL;
        expect(await answers(CAROL)).to.deep.equal(['no_access', 'no_access', 'open']);
        expect(await last()).to.equal('open');
        expect(await answers(DANA)).to.deep.equal(['open', 'open', 'open']);
      });

      it('with the list its run was given worked out from the rows', async () => {
        ask();
        say([OPEN], list());
        closedTurn();
        // The asker lost the file as well: their run was given everything but that answer.
        const viewer = viewerOf(DANA, ORG);
        ask();
        const given = await sourcesGivenBy(viewer, rows, rows.filter((r) => r.seq !== 4), { ownerId: DANA });
        expect(given.readCut, 'all it was given is named').to.equal(undefined);
        say([], given);
        expect(await last()).to.equal('open');
        // Given that answer, it is judged by the closed file.
        rows.at(-1)!.sourcesGiven = await sourcesGivenBy(viewer, rows.slice(0, -1), rows.slice(0, -1), { ownerId: DANA });
        expect(await last()).to.equal('no_access');
      });
    });

    describe('is hidden with it', () => {
      const GIVEN: Array<[string, unknown]> = [
        ['given the closed answer', list(CLOSED)],
        ['given one that read the closed file without citing it', { ...list(), read: [CLOSED] }],
        ['given a question that picked the closed file', { ...list(), picked: [CLOSED] }],
        ['given a question that picked it while it was closed to the asker', { ...list(), unopened: [CLOSED] }],
        ['given something its list does not name', { ...list(), readCut: true }],
        ['given more than is kept', { recordIds: [], tooMany: true, readCut: true, complete: false }],
        ['given a source its list lost', { recordIds: [], complete: false }],
        ['with no list', undefined],
        ['with an empty column for a list', null],
        ['with a list that cannot be read', {}],
        ['that took in an answer which came while its run was checked', { ...list(), readCut: true, tooMany: true, complete: false }],
        ['that a regeneration made of the closed one', withSourcesLeft(list(), list(CLOSED) as never)],
      ];
      for (const [what, given] of GIVEN)
        it(`one ${what}`, async () => {
          closedTurn();
          ask();
          say([], given);
          expect(await last()).to.not.equal('open');
        });

      it('its plain repeat, and that one said again two turns later', async () => {
        closedTurn();
        ask();
        say([], list(CLOSED));
        ask();
        say([OPEN], list());
        ask();
        say([], list(CLOSED, OPEN));
        expect(await answers(CAROL)).to.deep.equal(['no_access', 'no_access', 'open', 'no_access']);
        // The asker's own answers given the file go with it as before.
        opens[DANA] = [OPEN];
        expect(await answers(DANA)).to.deep.equal(['no_longer_accessible', 'no_longer_accessible', 'open', 'no_longer_accessible']);
      });

      it('one from a memory of the closed file', async () => {
        closedTurn();
        ask();
        say([], list(), stored([CLOSED]));
        expect(await last()).to.equal('no_access');
      });

      it('one a memory reached, or given an answer one reached, as its label or its lists say', async () => {
        const cases: Array<[unknown, Fields, string]> = [
          [list(), {}, 'open'],
          [list(), { sourcesRead: { ...list(), memories: true } }, 'no_access'],
          [{ ...list(), memories: true }, {}, 'no_access'],
          [list(), { label: { complete: true, sources: [], memories: ['m1'] } }, 'no_access'],
        ];
        for (const [given, over, shown] of cases) {
          rows = [];
          closedTurn();
          ask();
          say([], given, over);
          const why = JSON.stringify([given, over]);
          expect(await last(), why).to.equal(shown);
          expect((await answers(DANA)).at(-1), why).to.equal('open');
        }
      });

      const OWN: Array<[string, Fields]> = [
        ['does not say what it read', { sourcesRead: undefined }],
        ['read something it does not name, as an old file of the workspace', { sourcesRead: { recordIds: [], complete: false, callsCounted: true }, parts: [step('run_code')] }],
        ['used a tool that names nothing', { sourcesRead: list(), parts: [step('mcp_tracker__list')] }],
        ['was stopped before it said what it was given', { status: 'stopped', sourcesGiven: undefined, sourcesRead: undefined }],
      ];
      for (const [what, over] of OWN)
        it(`one that ${what}`, async () => {
          closedTurn();
          ask();
          say([], list(), over);
          expect(await last()).to.not.equal('open');
        });

      it('one after an answer stored without a list, whether that one is hidden itself or not', async () => {
        closedTurn({ sourcesGiven: undefined });
        ask();
        say([OPEN], list());
        expect(await last(), 'the hidden one has none').to.equal('no_access');

        rows = [];
        closedTurn();
        ask();
        // The reader's own answer is not hidden with an earlier one; it says nothing of what it was given.
        say([OPEN], undefined, { requestedBy: CAROL });
        ask();
        say([OPEN], list());
        expect(await last(), 'one between them has none').to.equal('no_access');
      });

      it('one after an answer hidden because what it used is not known', async () => {
        closedTurn({ citations: [], sourcesRead: list(), label: undefined, parts: [step('mcp_tracker__list')] });
        ask();
        say([OPEN], list());
        expect((await answers(CAROL))[0]).to.equal('sources_not_known');
        expect(await last()).to.not.equal('open');
      });

      it('one after an answer that could not be checked', async () => {
        closedTurn();
        ask();
        say([OPEN], list());
        silent = [CLOSED];
        expect(await last()).to.not.equal('open');
      });

      it("one after an answer kept to an agent's users", async () => {
        closedTurn({ agentUsersOnly: ['agent-1'] });
        ask();
        say([OPEN], list());
        expect(await last()).to.equal('no_access');
      });

      for (const [what, question] of [
        ['quotes an answer', { content: 'Quoted excerpt:\n"""\nthe closed words\n"""\n\nsay it in French' }],
        ['quotes an answer after a blank line', { content: '\n  Quoted excerpt:\n"""\nthe closed words\n"""\n\nsay it in French' }],
        ['replies to an answer', { replyTo: { messageId: '2'.padStart(24, '0'), excerpt: 'the closed words' } }],
        ['answers a question card', { content: 'User selections:\nWhich one?: the closed words' }],
        ['decides an approval card', { content: 'Tool approval: allow' }],
      ] as Array<[string, Fields]>)
        it(`one after a question that ${what}, also a turn later`, async () => {
          closedTurn();
          ask(question);
          say([], list());
          expect(await last()).to.equal('no_access');
          ask();
          say([OPEN], list());
          expect(await last(), 'a turn later').to.equal('no_access');
        });

      for (const [who, content] of [
        ['its person', 'Slack thread context:\nBot: the closed words\n\nCurrent slack message/query: say it in French'],
        ['others', formatUntrustedThreadContextQuery('say it in French', ['Bob: the closed words'])],
      ] as const)
        it(`one to a question stored with what ${who} wrote in its Slack thread, with none hidden before it, and the next one`, async () => {
          ask({ content });
          say([], list());
          expect(await last()).to.equal('sources_not_known');
          expect((await answers(DANA))[0], 'its asker').to.equal('open');
          ask();
          say([OPEN], list());
          expect(await last(), 'a turn later').to.not.equal('open');
        });

      for (const [what, content] of [
        ['was stored with what its Slack thread says', 'Slack thread context:\nBot: the closed words\n\nCurrent slack message/query: say it in French'],
        ['quotes the closed answer', 'Quoted excerpt:\n"""\nthe closed words\n"""\n\nsay it in French'],
        ['answers a question card', 'User selections:\nWhich one?: the closed words'],
      ])
        it(`one that took in a message which ${what}, and the next ones`, async () => {
          closedTurn();
          ask();
          say([], list(), { parts: [{ type: 'user_input', content, messageSeq: 3 }] });
          expect(await last(), 'itself').to.equal('no_access');
          ask();
          say([OPEN], list());
          expect(await last(), 'the next one').to.equal('no_access');
          ask();
          say([], list());
          expect(await last(), 'with that message on an earlier page').to.equal('no_access');
        });

      describe("one after an answer whose turn searched an agent's own source", () => {
        const picked = (id: string, mentioned?: boolean): Fields => ({
          appliedFilters: { kb: [{ id, name: id, ...(mentioned !== undefined && { mentioned }) }] },
        });
        const turns = async (filters: Fields): Promise<string[]> => {
          rows = [];
          ask(filters);
          say([OPEN], list());
          ask();
          say([], list(OPEN));
          await last();
          return answers(CAROL);
        };

        it("the reader can't open: no list names it", async () => {
          agent = { agentKey: 'agent-1' };
          expect(await turns(picked('kb-gone'))).to.deep.equal(['no_access', 'no_access']);
          deleted = ['kb-gone'];
          expect(await turns(picked('kb-gone')), 'deleted').to.deep.equal(['no_access', 'no_access']);
          expect(await turns(picked('kb-gone', true)), 'named with @, so listed where it was given').to.deep.equal(['no_access', 'open']);
        });

        it("the reader can't open, its entry already cut to a marker with no id", async () => {
          agent = { agentKey: 'agent-1' };
          expect(await turns({ appliedFilters: { kb: [{ redacted: true }] } })).to.deep.equal(['no_access', 'no_access']);
        });

        it('in a project as well', async () => {
          project = { projectId: 'cccccccccccccccccccccccc', projectVisibility: 'project' };
          expect(await turns(picked('kb-gone'))).to.deep.equal(['no_access', 'no_access']);
        });

        it('and opens where the reader can open that source', async () => {
          agent = { agentKey: 'agent-1' };
          opens[CAROL] = [OPEN, 'kb-open'];
          rows = [];
          ask(picked('kb-open'));
          say([CLOSED], list());
          ask();
          say([], list());
          expect(await last()).to.equal('open');
        });
      });

      it('any, for a token limited to some sources', async () => {
        // An answer that names no source is closed to such a token, and no later list tells of it.
        ask();
        say([], list());
        ask();
        say([OPEN], list());
        expect(await answers(CAROL)).to.deep.equal(['open', 'open']);
        const limited = await runWithRequestContext({ rootId: 'r' }, () => {
          setContextIdentity({ userId: CAROL, orgId: ORG });
          setContextKnowledgeLimit({ apps: ['app-1'], recordGroups: [], records: [] });
          return answers(CAROL);
        });
        expect(limited).to.deep.equal(['no_access', 'no_access']);
      });
    });

    describe('after an answer a deleted source emptied', () => {
      const emptiedTurn = (over: Fields = {}): void => {
        deleted = removed = [CLOSED];
        const { citationId, citationData } = cite(CLOSED);
        const citation = { citationId, citationData: { ...citationData, metadata: { ...citationData.metadata, recordDeleted: true } } };
        closedTurn({ content: '', sourceRemoved: true, citations: [citation], ...over });
      };
      const olderText = { ...list(OPEN), readCut: true, olderText: true };

      it('one that could not be confirmed stays unconfirmed, and no later list is a way past it', async () => {
        emptiedTurn();
        ask();
        // Made with a memory, and nothing here can say whether its reader may see that.
        say([], list(), { label: { complete: true, sources: [], memories: ['m1'] }, sourcesRead: list() });
        ask();
        say([OPEN], list());
        const [emptied, middle, later] = await answers(CAROL);
        expect([emptied, middle], 'an emptied one is not hidden itself').to.deep.equal(['open', 'access_check_unavailable']);
        expect(later).to.not.equal('open');
        expect(await last()).to.not.equal('open');
      });

      it("the asker's own that was given older text, with a token limited to some sources, goes with one of someone else before it", async () => {
        const limited = (): Promise<string[]> =>
          runWithRequestContext({ rootId: 'r' }, () => {
            setContextIdentity({ userId: CAROL, orgId: ORG });
            setContextKnowledgeLimit({ apps: ['app-1'], recordGroups: [], records: [] });
            return answers(CAROL);
          });
        const own = { requestedBy: CAROL, senderId: CAROL };
        const later = (): void => {
          ask();
          say([OPEN], olderText);
          ask({ authorUserId: CAROL, senderId: CAROL });
          say([OPEN], olderText, own);
        };
        ask();
        say([OPEN], list());
        later();
        expect((await limited()).at(-1), 'nothing emptied').to.equal('open');
        rows = [];
        emptiedTurn();
        later();
        const [emptied, , itsAskers] = await limited();
        expect(emptied, 'an emptied one is not hidden itself').to.equal('open');
        expect(itsAskers, 'limited').to.not.equal('open');
        expect((await answers(CAROL)).at(-1), 'not limited').to.equal('open');
      });

      it("in a copy, its owner's own that names nothing goes with a listed one of someone else before it", async () => {
        owner = CAROL;
        const copied = (said: string): Fields => ({ requestedBy: undefined, copied: true, metadata: { partAuthorId: said } });
        const turns = (): void => {
          ask(copied(DANA));
          add('bot_response', { ...copied(DANA), sourcesRead: list(OPEN) });
          ask(copied(CAROL));
          add('bot_response', copied(CAROL));
        };
        turns();
        expect(await answers(CAROL), 'nothing emptied').to.deep.equal(['open', 'open']);
        rows = [];
        emptiedTurn(copied(CAROL));
        turns();
        const [emptied, theirs, own] = await answers(CAROL);
        expect(emptied, 'an emptied one is not hidden itself').to.equal('open');
        expect([theirs, own]).to.not.include('open');
      });
    });

    describe("in a chat two people write in, the co-writer's answer that used nothing", () => {
      const byCarol = { senderId: CAROL, requestedBy: CAROL };
      /** Carol's question and its answer, with the list worked out as her run is admitted; as the chat's owner reads it. */
      const carolAsks = async (): Promise<string> => {
        const history = await senderHistoryCheck(() => appConfig)({ orgId: ORG, actorId: CAROL, sessionId: CHAT });
        ask(byCarol);
        say([], history?.given, byCarol);
        return (await answers(DANA)).at(-1) ?? 'none';
      };

      it("is shown to the chat's owner, also after an answer the owner was given without a file they lost", async () => {
        closedTurn();
        expect(await carolAsks()).to.equal('open');
        opens[DANA] = [OPEN];
        ask();
        say([], list());
        expect(await carolAsks()).to.equal('open');
        expect(await carolAsks()).to.equal('open');
      });

      it('is hidden after one of their own that cannot say what it used, and while its own list is missing', async () => {
        ask(byCarol);
        say([], list(), { ...byCarol, parts: [step('mcp_tracker__list')], sourcesRead: list() });
        expect(await carolAsks()).to.equal('sources_not_known');
        expect(await carolAsks()).to.equal('sources_not_known');

        rows = [];
        closedTurn();
        opens[DANA] = [OPEN];
        await carolAsks();
        rows.at(-1)!.sourcesGiven = undefined;
        rows.at(-1)!.sourcesRead = undefined;
        expect((await answers(DANA)).at(-1)).to.not.equal('open');
      });
    });

    it("a question's own words are shown as they were asked", async () => {
      closedTurn();
      ask({ content: 'is the closed word right?' });
      say([], list(CLOSED));
      const seen = await read(CAROL);
      expect(seen[2]?.content).to.equal('is the closed word right?');
      expect(reasonOf(seen[3])).to.equal('no_access');
    });
  });
}
