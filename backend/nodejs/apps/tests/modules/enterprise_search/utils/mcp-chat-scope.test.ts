import 'reflect-metadata';
import { expect } from 'chai';
import { requestScopeOf, keepChatScopeForMcp } from '../../../../src/modules/enterprise_search/utils/mcp-chat-scope';
import { storedScopeOf } from '../../../../src/modules/enterprise_search/utils/stored-scope';
import { setConversationRepository } from '../../../../src/libs/repositories/conversation';
import { runWithOrgContext } from '../../../../src/libs/context/orgContext';

const ORG = '6b2a5f9d52ad4fdc5322d001', ME = '6b2a5f9d52ad4fdc5322d002', OTHER = '6b2a5f9d52ad4fdc5322d003';
const CHAT = '6b2a5f9d52ad4fdc5322d004';
const node = (id: string, mentioned?: boolean) => ({ id, name: `name of ${id}`, ...(mentioned !== undefined && { mentioned }) });

describe('a chat continued by the MCP chat tool', () => {
  afterEach(() => setConversationRepository());

  /** The body after the middleware; `rows` newest first, in a chat that `owner` owns. */
  const turn = async (rows: object[], body: Record<string, unknown> = { query: 'next' }, surface = 'mcp', owner = ME) => {
    const asked: unknown[] = [];
    setConversationRepository({
      findHarnessSession: async (id: string, org: string) => (id === CHAT && org === ORG ? { session: { userId: owner } } : null),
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
});
