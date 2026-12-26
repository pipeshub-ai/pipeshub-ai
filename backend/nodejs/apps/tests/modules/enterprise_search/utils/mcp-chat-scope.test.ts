import 'reflect-metadata';
import { expect } from 'chai';
import { requestScopeOf, keepChatScopeForMcp } from '../../../../src/modules/enterprise_search/utils/mcp-chat-scope';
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
        previousConversations: [], isNewConversation: false, measurementFrames: false, project: chatProject as never,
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
    const sources = ({ older }: { older: unknown }) => {
      const { strictScope: _strict, ...rest } = older as Record<string, unknown>;
      return rest;
    };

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
        // The chat left its project since.
        isOff((await turn([{ appliedFilters: storedScopeOf(body) }])).body);
      }
    });

    it("a project chat nobody narrowed goes on with the project's own sources, as listed, and stores them", async () => {
      const people = [{ roles: ['author'], ids: ['p-1'], labels: ['A name'] }];
      const stored = { apps: [], kb: [node(A), node(B)], narrowed: false, people };
      const { body } = await inProject([{ appliedFilters: stored }]);
      const filters = { apps: [], kb: [A, B], people: [{ roles: ['author'], ids: ['p-1'] }] };
      expect(body.appliedFilters).to.deep.equal(stored);
      expect(asked(body, project)).to.deep.equal({ durable: filters, older: filters, strictScope: true });
      expect(asked(body).older, 'the project is not loaded').to.deep.equal(filters);
      expect(asked((await turn([{ appliedFilters: storedScopeOf(body) }])).body).older, 'the chat left its project').to.deep.equal(filters);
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
        const left = (await turn([{ appliedFilters: storedScopeOf(body) }])).body;
        for (const kept of [body, left]) {
          const run = asked(kept);
          expect([run.durable, sources(run), run.strictScope]).to.deep.equal([null, { apps: [], kb: [] }, true]);
        }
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

    it('outside a project a question that only names sources decides, unless it names every source picked before', async () => {
      const names = (...ids: string[]) => ({ appliedFilters: { apps: [], kb: ids.map((id) => node(id, true)) } });
      const picks = (...ids: string[]) => ({ appliedFilters: { apps: [], kb: ids.map((id) => node(id)) } });
      for (const sessionType of ['chat', 'agent']) {
        const filtersOf = async (...rows: object[]) => (await turn(rows, undefined, 'mcp', ME, { sessionType })).body.filters;
        expect(await filtersOf(names(A), picks(A)), 'it may have been picked still').to.deep.equal({ apps: [], kb: [A] });
        expect(await filtersOf(names(A, B), picks(A))).to.deep.equal({ apps: [], kb: [A] });
        expect(await filtersOf(names(B), picks(A)), 'the pick was removed').to.equal(undefined);
        expect(await filtersOf(names(B), picks(A, B)), 'one of the picks was removed').to.equal(undefined);
        expect(await filtersOf(names(B), picks())).to.equal(undefined);
        expect(await filtersOf(names(A), {}, picks(A)), 'nothing picked in between').to.equal(undefined);
      }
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
