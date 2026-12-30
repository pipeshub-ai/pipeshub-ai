import 'reflect-metadata';
import { expect } from 'chai';
import { requestScopeOf, keepChatScopeForMcp, PLACES_NOT_KEPT_MESSAGE } from '../../../../src/modules/enterprise_search/utils/mcp-chat-scope';
import { storedScopeOf } from '../../../../src/modules/enterprise_search/utils/stored-scope';
import { buildAiChatRequest } from '../../../../src/modules/enterprise_search/utils/ai-chat-payload';
import { chatTurnInput } from '../../../../src/modules/agent-harness/transport/chat-turn-route';
import { setConversationRepository } from '../../../../src/libs/repositories/conversation';
import { runWithOrgContext } from '../../../../src/libs/context/orgContext';

const ORG = '6b2a5f9d52ad4fdc5322d001', ME = '6b2a5f9d52ad4fdc5322d002', OTHER = '6b2a5f9d52ad4fdc5322d003';
const CHAT = '6b2a5f9d52ad4fdc5322d004';
const node = (id: string, mentioned?: boolean) => ({ id, name: `name of ${id}`, ...(mentioned !== undefined && { mentioned }) });

describe('a chat continued by the MCP chat tool', () => {
  afterEach(() => setConversationRepository());

  /** The body after the middleware; `rows` newest first, in a chat that `owner` owns. */
  const turn = async (rows: object[], body: Record<string, unknown> = { query: 'next' }, surface = 'mcp', owner = ME, chat: { projectId?: string; sessionType?: string } = {}) => {
    const asked: unknown[] = [];
    setConversationRepository({
      findHarnessSession: async (id: string, org: string) => (id === CHAT && org === ORG ? { session: { userId: owner, projectId: chat.projectId }, sessionType: chat.sessionType ?? 'chat' } : null),
      listMessages: async (id: string, q: { skip: number; limit: number }) => {
        asked.push([id, q]);
        return rows.slice(q.skip, q.skip + q.limit).map((dto) => ({ dto: { messageType: 'user_query', content: 'q', ...dto } }));
      },
    } as never);
    const req = { body, params: { conversationId: CHAT }, user: { userId: ME, orgId: ORG }, header: () => surface };
    let error: unknown;
    await runWithOrgContext({ orgId: ORG } as never, () => keepChatScopeForMcp(req as never, {} as never, (e?: unknown) => { error = e; }));
    return { body: req.body, asked, error };
  };
  const scoped = { appliedFilters: { apps: [], kb: [node('kb-1')], records: [node('r-1')], createdAfter: '2026-01-01' } };
  const SCOPE = {
    filters: { apps: [], kb: ['kb-1'], records: ['r-1'] },
    appliedFilters: { apps: [], kb: [node('kb-1')], records: [node('r-1')] },
    createdAfter: '2026-01-01',
  };

  it("asks with the sources and dates of the caller's last question", async () => {
    const { body, asked } = await turn([scoped, { appliedFilters: { kb: [node('older')] } }]);
    expect(body).to.deep.equal({ query: 'next', ...SCOPE });
    expect(asked).to.deep.equal([[CHAT, { orgId: ORG, order: 'desc', skip: 0, limit: 50, messageTypes: ['user_query'] }]]);
  });

  it('looks past the answers to a card, which decide no sources', async () => {
    const cards = [{ content: 'Tool approval: allow' }, { content: 'User selections:\nA' }];
    expect((await turn([...cards, scoped])).body).to.deep.equal({ query: 'next', ...SCOPE });
  });

  it("takes nothing from another person's question", async () => {
    expect((await turn([{ ...scoped, authorUserId: OTHER }])).body).to.deep.equal({ query: 'next' });
    expect((await turn([scoped], undefined, 'mcp', OTHER)).body, "the owner's own row names nobody").to.deep.equal({ query: 'next' });
    expect((await turn([{ ...scoped, authorUserId: ME }], undefined, 'mcp', OTHER)).body).to.deep.equal({ query: 'next', ...SCOPE });
  });

  it("reads on past any number of other people's questions, to the start of the chat", async () => {
    const others = Array.from({ length: 120 }, () => ({ authorUserId: OTHER }));
    const found = await turn([...others, scoped]);
    expect(found.body).to.deep.equal({ query: 'next', ...SCOPE });
    expect(found.asked).to.have.length(3);
    expect((await turn(others.slice(0, 100))).body, 'no question of the caller').to.deep.equal({ query: 'next' });
  });

  it('dates sent with the follow-up win over the stored ones', async () => {
    const { body } = await turn([scoped], { query: 'next', createdAfter: '2026-06-01' });
    expect(body).to.deep.equal({ query: 'next', ...SCOPE, createdAfter: '2026-06-01' });
  });

  it('leaves a question asked without sources, one that sends its own, and every other caller alone', async () => {
    expect((await turn([{}, scoped])).body).to.deep.equal({ query: 'next' });
    const own = { query: 'next', filters: { kb: ['kb-2'] } };
    expect(await turn([scoped], { ...own })).to.deep.include({ body: own, asked: [] });
    expect(await turn([scoped], { query: 'next' }, 'web')).to.deep.include({ body: { query: 'next' }, asked: [] });
  });

  it('fails the turn when the last question cannot be read', async () => {
    setConversationRepository({ findHarnessSession: async () => { throw new Error('store down'); } } as never);
    const req = { body: { query: 'next' }, params: { conversationId: CHAT }, user: { userId: ME }, header: () => 'mcp' };
    let error: unknown;
    await runWithOrgContext({ orgId: ORG } as never, () => keepChatScopeForMcp(req as never, {} as never, (e?: unknown) => { error = e; }));
    expect(error).to.be.instanceOf(Error);
  });

  it('reads a stored scope as the page does when it opens the chat', () => {
    const filtersOf = (stored: Parameters<typeof requestScopeOf>[0]) => requestScopeOf(stored).filters;
    expect(filtersOf({ kb: [node('a', false), node('named', true)] })).to.deep.equal({ kb: ['a'] });
    expect(requestScopeOf({ apps: [], kb: [node('named', true)] }), 'only named with @').to.deep.equal({});
    expect(filtersOf({ apps: [], kb: [] }), 'every source switched off').to.deep.equal({ apps: [], kb: [] });
    expect(requestScopeOf({ apps: [], kb: [], records: [] }), 'a row from before missing lists were kept absent').to.deep.equal({});
    expect(filtersOf({ people: [{ roles: ['author'], ids: ['p-1'], labels: ['A name'] }] }))
      .to.deep.equal({ people: [{ roles: ['author'], ids: ['p-1'] }] });
  });

  it('a second follow-up keeps what the first one kept, people and dates included', () => {
    const stored = { kb: [node('kb-1'), node('named', true)], people: [{ roles: ['author'], ids: ['p-1'], labels: ['A name'] }], createdAfter: '2026-01-01' };
    const first = requestScopeOf(stored);
    expect(requestScopeOf(storedScopeOf(first)!)).to.deep.equal(first);
    expect(first.filters).to.deep.equal({ kb: ['kb-1'], people: [{ roles: ['author'], ids: ['p-1'] }] });
  });

  describe('keeps the sources the chat was limited to, on both routes', () => {
    const A = '11111111-1111-4111-8111-111111111111', B = '22222222-2222-4222-8222-222222222222';
    const PROJECT = '6b2a5f9d52ad4fdc5322d005';
    const project = { _id: PROJECT, instructions: '', tools: [], knowledgeScope: { apps: [], kb: [A, B] } };
    const named = { ...node(A, true), picked: true };
    const inProject = (rows: object[]) => turn(rows, undefined, 'mcp', ME, { projectId: PROJECT });

    /** What the durable route admits (null: it leaves the turn to the older route), and what that one sends on. */
    const asked = (body: Record<string, unknown>, chatProject?: object) => {
      const { filters, strictScope } = buildAiChatRequest({ kind: 'assistant' }, body, {
        previousConversations: [], isNewConversation: false, measurementFrames: false, inProject: chatProject !== undefined, project: chatProject as never,
      }).payload;
      return { durable: chatTurnInput(body, 'chat')?.filters ?? null, older: filters, strictScope };
    };

    it('a picked source the question also named with @', async () => {
      const { body } = await turn([{ appliedFilters: { apps: [], kb: [named, node(B, true)] } }]);
      const filters = { apps: [], kb: [A] };
      expect(asked(body)).to.deep.equal({ durable: filters, older: filters, strictScope: undefined });
      expect(body.appliedFilters, 'named in that question, not in this one').to.deep.equal({ apps: [], kb: [node(A)] });
      expect(asked((await inProject([{ appliedFilters: { apps: [], kb: [named], narrowed: true } }])).body, project))
        .to.deep.equal({ durable: filters, older: filters, strictScope: true });
    });

    /** The older route's filters without the mark that keeps the question in its project. */
    const sources = ({ older }: { older: unknown }) =>
      Object.fromEntries(Object.entries(older as Record<string, unknown>).filter(([key]) => key !== 'strictScope'));

    it('every source of a project chat turned off stays off, in the next follow-up too', async () => {
      for (const appliedFilters of [
        { apps: [], kb: [], narrowed: true },
        { apps: [], kb: [] },
        { apps: [], kb: [node(A, true)], narrowed: true },
      ]) {
        const isOff = (body: Record<string, unknown>, chatProject?: object) => {
          const run = asked(body, chatProject);
          expect([run.durable, sources(run), run.strictScope], JSON.stringify(appliedFilters)).to.deep.equal([null, { apps: [], kb: [] }, true]);
        };
        const { body } = await inProject([{ appliedFilters }]);
        isOff(body, project);
        isOff((await inProject([{ appliedFilters: storedScopeOf(body) }])).body, project);
        // The chat left its project since: it can't be asked in nothing for ever, so that is said.
        expect((await turn([{ appliedFilters: storedScopeOf(body) }])).error).to.include({ statusCode: 422 });
      }
    });

    it("a project chat nobody narrowed goes on with the project as it is now, and stores what was shown", async () => {
      const people = [{ roles: ['author'], ids: ['p-1'], labels: ['A name'] }];
      const stored = { apps: [], kb: [node(A)], narrowed: false, people };
      const { body } = await inProject([{ appliedFilters: stored }]);
      expect(body.appliedFilters).to.deep.equal(stored);
      // Asked as the page asks: no source named, so the project's own lists are read, below app level and those added since too.
      const live = { ...project, knowledgeScope: { apps: [], kb: [A, B], records: ['r-1'] } };
      const run = asked(body, live);
      expect(run.durable).to.equal(null);
      expect(sources(run)).to.deep.equal({ apps: [], kb: [A, B], records: ['r-1'], people: [{ roles: ['author'], ids: ['p-1'] }] });
      const swapped = { ...project, knowledgeScope: { apps: [], kb: [B] } };
      expect(sources(asked(body, swapped)), 'a source taken out of the project').to.deep.include({ kb: [B] });
      expect(asked(body), 'the project is not loaded').to.deep.include({ strictScope: true });
      expect(sources(asked(body))).to.deep.include({ apps: [], kb: [] });
      const left = asked((await turn([{ appliedFilters: storedScopeOf(body) }])).body);
      expect(sources(left), 'the chat left its project').to.deep.include({ apps: [], kb: [A] });
    });

    it('a project question with no source to name keeps to its project, also when that is not loaded', async () => {
      for (const rows of [
        [{ appliedFilters: { apps: [], kb: [node(A, true)], narrowed: false } }],
        [{ appliedFilters: { apps: [], kb: [{ redacted: true }], narrowed: false } }],
        [{ appliedFilters: { apps: [], kb: [node(A, true)] } }],
        [{}],
        [{ authorUserId: OTHER }],
      ]) {
        const { body } = await inProject(rows);
        expect(sources(asked(body, project)), JSON.stringify(rows)).to.deep.equal({ apps: [], kb: [A, B] });
        const run = asked(body);
        expect([run.durable, sources(run), run.strictScope]).to.deep.equal([null, { apps: [], kb: [] }, true]);
        expect((await turn([{ appliedFilters: storedScopeOf(body) }])).error, 'the chat left it').to.include({ statusCode: 422 });
      }
    });

    it('a project question that does not say which sources the chat is on leaves it to the one before it', async () => {
      const onlyNames = { appliedFilters: { apps: [], kb: [node(B, true)], createdAfter: '2026-02-02' } };
      const others = Array.from({ length: 60 }, () => ({ authorUserId: OTHER }));
      const limited = { appliedFilters: { apps: [], kb: [node(A)], createdAfter: '2026-01-01' } };
      const { body } = await inProject([onlyNames, ...others, limited]);
      expect(asked(body, project).older).to.deep.equal({ apps: [], kb: [A] });
      expect(body.createdAfter, "the latest question's dates").to.equal('2026-02-02');
      // In a project: a question asked of the web stores no scope.
      expect(asked((await inProject([{}, limited])).body, project).older).to.deep.equal({ apps: [], kb: [A] });
      expect(asked((await inProject([{}, { appliedFilters: { apps: [], kb: [], narrowed: true } }])).body, project).older)
        .to.deep.include({ apps: [], kb: [] });
      expect((await turn([onlyNames])).body, 'none before it').to.deep.equal({ query: 'next', createdAfter: '2026-02-02' });
    });

    describe('the question that decides what a follow-up is limited to', () => {
      const lists = (kb: object[], more: object = {}) => ({ appliedFilters: { apps: [], kb, ...more } });
      const picks = (...ids: string[]) => lists(ids.map((id) => node(id)));
      const names = (...ids: string[]) => lists(ids.map((id) => node(id, true)));
      const namesOnly = (...ids: string[]) => lists(ids.map((id) => ({ ...node(id, true), picked: false })));
      /** A question asked in a project: it says whether the sources were narrowed. */
      const inside = {
        picks: (...ids: string[]) => lists(ids.map((id) => node(id)), { narrowed: true }),
        off: lists([], { narrowed: true }),
        own: lists([node(A), node(B)], { narrowed: false }),
      };
      /** Stores no lists: asked of the web in a project, or with nothing picked outside one. */
      const silent = {};
      const dated = { appliedFilters: { createdAfter: '2026-01-01' } };
      const NOTHING = 'nothing', REFUSED = 'refused', PROJECT_OWN = "the project's own", EVERYTHING = 'everything';
      type Outcome = string | string[];

      const outcome = (body: Record<string, unknown>): Outcome => {
        const filters = body.filters as { kb?: string[]; strictScope?: boolean } | undefined;
        if (body.noSources === true) return NOTHING;
        if (filters?.kb?.length) return filters.kb;
        // With the project loaded it is expanded; without one nothing is searched.
        if (filters?.strictScope === true) return PROJECT_OWN;
        return EVERYTHING;
      };

      // [the caller's questions, newest first; in the project; outside one]
      const cases: [string, object[], Outcome, Outcome][] = [
        ['picked', [picks(A)], [A], [A]],
        ['picked in a project', [inside.picks(A)], [A], [A]],
        ['every project source off', [inside.off], NOTHING, REFUSED],
        ['a project nobody narrowed', [inside.own], PROJECT_OWN, [A, B]],
        ['asked while no pick could be opened, here with a name', [lists([node(B, true)], { narrowed: true }), picks(A)], NOTHING, REFUSED],
        ['nothing stored', [silent], PROJECT_OWN, EVERYTHING],
        // A question without lists.
        ['off, then without lists', [silent, inside.off], NOTHING, REFUSED],
        ['off, then without lists many times', [silent, dated, silent, inside.off], NOTHING, REFUSED],
        ['picked in a project, then without lists', [silent, inside.picks(A)], [A], [A]],
        ['picked in a project, then dates only', [dated, inside.picks(A)], [A], [A]],
        ['nobody narrowed, then without lists', [silent, inside.own], PROJECT_OWN, [A, B]],
        ['picked outside a project, then without lists', [silent, picks(A)], [A], EVERYTHING],
        // A question that only names sources with @.
        ['names one, nothing before', [names(A)], PROJECT_OWN, EVERYTHING],
        ['picked, then names it: it may be picked still', [names(A), picks(A)], [A], [A]],
        ['picked, then names it and another', [names(A, B), picks(A)], [A], [A]],
        ['picked, then names it and says it is not picked', [namesOnly(A), picks(A)], [A], EVERYTHING],
        ['picked, then names another', [names(B), picks(A)], [A], EVERYTHING],
        ['two picked, then names one', [names(B), picks(A, B)], [A, B], EVERYTHING],
        ['picked, then another, then the first again', [names(A), names(B), picks(A)], [A], EVERYTHING],
        ['picked, named twice', [names(A), names(A), picks(A)], [A], [A]],
        ['picked, then none, then names it', [names(A), silent, picks(A)], [A], EVERYTHING],
        ['off, then names one', [names(B), inside.off], NOTHING, REFUSED],
        ['off, then names one and says it is not picked', [namesOnly(B), silent, inside.off], NOTHING, REFUSED],
        // A newer question that says decides alone.
        ['off, then picked', [picks(B), inside.off], [B], [B]],
        ['picked, then off', [inside.off, picks(A)], NOTHING, REFUSED],
        ['picked, then nobody narrowed', [silent, inside.own, inside.picks(A)], PROJECT_OWN, [A, B]],
      ];
      for (const [title, rows, within, outside] of cases) {
        it(title, async () => {
          expect(outcome((await inProject(rows)).body), 'in the project').to.deep.equal(within);
          const { body, error } = await turn(rows);
          if (error) expect(error).to.include({ statusCode: 422, message: PLACES_NOT_KEPT_MESSAGE });
          expect(error ? REFUSED : outcome(body), 'outside a project').to.deep.equal(outside);
        });
      }

      it('is found behind more questions than one read holds, and the next follow-up keeps the same', async () => {
        const web = Array.from({ length: 70 }, () => silent);
        const { body, asked: reads } = await inProject([...web, inside.off]);
        expect(reads).to.have.length(2);
        expect(outcome(body)).to.equal(NOTHING);
        expect(outcome((await inProject([{ appliedFilters: storedScopeOf(body) }, ...web, inside.off])).body)).to.equal(NOTHING);
      });

      it("decides an agent's chat as one outside a project", async () => {
        const filtersOf = async (...rows: object[]) => (await turn(rows, undefined, 'mcp', ME, { sessionType: 'agent', projectId: PROJECT })).body.filters;
        expect(await filtersOf(names(A), picks(A))).to.deep.equal({ apps: [], kb: [A] });
        expect(await filtersOf(names(B), picks(A))).to.equal(undefined);
        expect(await filtersOf(silent, picks(A))).to.equal(undefined);
      });
    });

    it("goes on with what a project question sent without the page's names was asked with", async () => {
      const next = async (body: Record<string, unknown>) =>
        asked((await inProject([{ appliedFilters: storedScopeOf(body, true) }])).body, project).older;
      const none = asked({ noSources: true }, project).older, whole = asked({}, project).older;
      expect(none).to.not.deep.equal(whole);

      expect(await next({ noSources: true })).to.deep.include(none);
      expect(await next({ filters: { apps: [], kb: [] }, noSources: true })).to.deep.include(none);
      expect(await next({ filters: { apps: [], kb: [] } })).to.deep.include(whole);
      expect(await next({ filters: { apps: [], kb: [B] } })).to.deep.include({ apps: [], kb: [B] });
      // Once the chat has left the project, none is not everything.
      const left = await turn([{ appliedFilters: storedScopeOf({ noSources: true }, true) }]);
      expect(left.error).to.include({ statusCode: 422 });
    });

    it('a source stored without its id: left out beside one that is open, and refused alone', async () => {
      const closed = { redacted: true, name: 'Restricted source' };
      for (const run of [(rows: object[]) => turn(rows), inProject]) {
        const alone = await run([{ appliedFilters: { apps: [], kb: [closed] } }]);
        expect(alone.error).to.include({ statusCode: 422 });
        expect(alone.body).to.deep.equal({ query: 'next' });
        const { body } = await run([{ appliedFilters: { apps: [], kb: [closed, node(A)] } }]);
        expect(asked(body).durable).to.deep.equal({ apps: [], kb: [A] });
        expect(asked(body, project).older).to.deep.equal({ apps: [], kb: [A] });
      }
    });

    it('a pick stored without its id decides past later questions that say no sources, outside a project too', async () => {
      const closed = { redacted: true, name: 'Restricted source' };
      const later = [{ appliedFilters: { apps: [], kb: [{ ...node(B), mentioned: true }] } }, {}];
      for (const newer of [...later.map((row) => [row]), later]) {
        const alone = await turn([...newer, { appliedFilters: { apps: [], kb: [closed] } }]);
        expect(alone.error).to.include({ statusCode: 422 });
        expect(alone.body).to.deep.equal({ query: 'next' });
        const { body } = await turn([...newer, { appliedFilters: { apps: [], kb: [closed, node(A)] } }]);
        expect(asked(body).durable).to.deep.equal({ apps: [], kb: [A] });
      }
    });

    it('a question sent with `recordIds` alone is followed up in those records', async () => {
      for (const run of [(rows: object[]) => turn(rows), inProject]) {
        const { body } = await run([{ appliedFilters: storedScopeOf({ recordIds: [A] }, run === inProject) }]);
        expect(asked(body).durable).to.deep.equal({ records: [A] });
        expect(body).to.not.have.property('noSources');
      }
    });

    it('a question limited by people or entity filters that are not stored is not followed up without them', async () => {
      for (const filters of [{ people: [{ roles: ['author'], ids: ['p-1'] }] }, { kb: [A], entityFilters: { name: 'Acme' } }]) {
        const limited = { appliedFilters: storedScopeOf({ filters }) };
        for (const run of [(rows: object[]) => turn(rows), inProject]) {
          const { body, error } = await run([limited]);
          expect(error).to.include({ statusCode: 422 });
          expect(body).to.deep.equal({ query: 'next' });
        }
        expect((await turn([{ appliedFilters: { apps: [], kb: [node(A)] } }, limited])).error, 'as people and dates, the last question decides').to.equal(undefined);
        expect((await turn([{ ...limited, authorUserId: OTHER }])).error, "another person's question").to.equal(undefined);
      }
    });

    it('a source deleted since keeps its id, so the follow-up asks in that one alone', async () => {
      const filters = { apps: [], kb: [A] };
      const { body } = await turn([{ appliedFilters: { apps: [], kb: [node(A)] } }]);
      expect(asked(body)).to.deep.equal({ durable: filters, older: filters, strictScope: undefined });
      const gone = { ...project, knowledgeScope: { apps: [], kb: [B] } };
      expect(asked((await inProject([{ appliedFilters: { apps: [], kb: [node(A)], narrowed: true } }])).body, gone))
        .to.deep.include({ older: { apps: [], kb: [] }, strictScope: true });
    });

    it("an agent's chat reads its empty lists as before", async () => {
      const { body } = await turn([{ appliedFilters: { apps: [], kb: [] } }], undefined, 'mcp', ME, { sessionType: 'agent', projectId: PROJECT });
      expect(body).to.deep.equal({ query: 'next', filters: { apps: [], kb: [] }, appliedFilters: { apps: [], kb: [] } });
    });
  });
});
