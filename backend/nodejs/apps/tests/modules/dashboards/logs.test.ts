import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { setConversationRepository } from '../../../src/libs/repositories/conversation';
import { setDashboardRepository } from '../../../src/libs/repositories/dashboard';
import { getUserRepository } from '../../../src/libs/repositories/user';
import { readStored } from '../../../src/modules/dashboards/contract/reader';
import { DashboardsFeature } from '../../../src/modules/dashboards/feature';
import { DASHBOARD_EVENTS } from '../../../src/modules/notification/registry/dashboard-events';
import { resetNotifier, setNotifier } from '../../../src/modules/notification/registry/notifier';
import { captureLogRecords, newRequestId, recordsOf, type LogRecord } from '../../helpers/log-capture';
import { DashboardsHttp, RawBody, type Answer } from './support/dashboards-http';
import { ADA, as, DASHBOARD, dashboard, ORG, oneDashboard, twoTiles, WORDS, stubPeople } from './support/fake-dashboards';

const GONE = '64f0c0ffee0000000000000e';

describe('dashboards API: what its log lines say', () => {
  const api = new DashboardsHttp();
  let records: LogRecord[];
  before(() => api.start());
  after(() => api.stop());
  beforeEach(() => {
    records = captureLogRecords();
    sinon.stub(DashboardsFeature, 'isOn').resolves(true);
    stubPeople();
    setDashboardRepository(oneDashboard());
    api.answer = () => ({ body: { tiles: [{ tile: 't1', status: 'ok', value: 4242, sentence: [{ text: WORDS.value }] }], names: [{ kind: 'container', id: WORDS.container, name: WORDS.title }] } });
  });
  afterEach(() => {
    sinon.restore();
    setDashboardRepository();
    setConversationRepository(undefined);
  });

  /** Makes the call and gives the lines of its request, once the access line is written. */
  const linesOf = async (method: string, path: string, body?: unknown): Promise<{ got: Answer; lines: LogRecord[] }> => {
    const id = newRequestId('dash');
    const got = await api.call(method, path, { ...as(), 'x-request-id': id }, body);
    const lines = (): LogRecord[] => recordsOf(records, id);
    while (!lines().some((r) => r.message === 'http.request.end')) await new Promise((r) => setImmediate(r));
    return { got, lines: lines() };
  };
  const text = (lines: LogRecord[]): string =>
    JSON.stringify(lines, (_k, v: unknown) => (v instanceof Error ? Object.assign({}, v, { message: v.message, stack: v.stack, cause: (v as { cause?: unknown }).cause }) : v)).toLowerCase();
  const audits = (lines: LogRecord[]): unknown[] =>
    lines
      .filter((r) => String(r.message).startsWith('dashboard.'))
      .map((r) => ({ event: r.message, target: r.target, outcome: r.outcome, ...(r.reason ? { reason: r.reason } : {}), ...(r.metadata?.version ? { version: r.metadata.version } : r.version ? { version: r.version } : {}), ...(r.metadata?.origin ?? r.origin ? { origin: r.metadata?.origin ?? r.origin } : {}) }));

  it('hold no title, filter value, tile text, name of a query, key or number, whether it goes well or not', async () => {
    const refusal = { code: 'not_canonical', path: `queries.${WORDS.query}.where[0].${WORDS.value}`, use: 'labels' };
    const wrong = { ...twoTiles(), queries: { [WORDS.query]: { where: [{ field: WORDS.value }] } } };
    const answers = [
      api.answer,
      () => ({ status: 400, body: { detail: `Not understood: ${WORDS.value}`, details: { reasonCode: 'definition_refused', refusal } } }),
      () => ({ status: 503, body: { detail: WORDS.value } }),
      () => ({ status: 429, body: { detail: WORDS.value } }),
      () => ({ status: 422, body: { detail: [{ loc: ['body', WORDS.query], msg: WORDS.value }] } }),
      () => ({ status: 401, body: { detail: WORDS.value } }),
      () => ({ status: 418, body: { detail: { message: WORDS.value, [WORDS.query]: 1 } } }),
      () => ({ body: WORDS.value }),
      () => ({ dropped: true as const }),
    ];
    const calls: Array<[string, string, unknown?]> = [
      ['GET', `?search=${encodeURIComponent(WORDS.search)}`],
      ['GET', `?search=${encodeURIComponent(WORDS.search)}&limit=0`],
      ['GET', `/${DASHBOARD}?timezone=UTC`],
      ['POST', `/${DASHBOARD}/results`, { version: 3, timezone: 'UTC', tiles: ['t1', 't2'] }],
      ['POST', `/${DASHBOARD}/snapshots`, { version: 3, timezone: 'UTC' }],
      ['POST', '/preview', { definition: twoTiles(), timezone: 'UTC' }],
      ['POST', '/preview', { definition: twoTiles(), timezone: WORDS.value.repeat(20) }],
      ['POST', '', { definition: twoTiles() }],
      ['PUT', `/${DASHBOARD}`, { version: 3, shareRevision: 0, definition: twoTiles() }],
      ['POST', `/${DASHBOARD}/copy`, { version: 3 }],
      ['POST', `/${DASHBOARD}/take-out-unseen`, { version: 3, shareRevision: 0 }],
      ['PUT', `/${DASHBOARD}`, { version: 3, shareRevision: 0, definition: twoTiles(), extra: 1 }],
      ['GET', `/${DASHBOARD}/versions`],
      ['POST', `/${DASHBOARD}/restore`, { version: 3, shareRevision: 0, restore: 1 }],
      ['PUT', `/${encodeURIComponent(WORDS.title)}`, { version: 3, shareRevision: 0, definition: twoTiles() }],
    ];
    const said: string[] = [];
    for (const answer of answers) {
      api.answer = answer;
      for (const call of calls) said.push(text((await linesOf(...call)).lines));
    }
    // refused before it is stored, by the contract's own reader
    const { checkStored } = await import('../../../src/modules/dashboards/contract/reader');
    setDashboardRepository({ ...oneDashboard(), create: async ({ definition }: { definition: unknown }) => checkStored(definition) } as never);
    const refused = await linesOf('POST', '', { definition: wrong });
    expect(refused.got.status).to.equal(400);
    said.push(text(refused.lines));
    // refused by the checks every route has, whose words name the place: the client is told it, the log is not
    const tooLong = await linesOf('POST', '', { definition: { ...twoTiles(), queries: { [WORDS.query]: { where: Array.from({ length: 10_001 }, () => 0) } } } });
    expect([tooLong.got.status, tooLong.got.text.includes(WORDS.query)]).to.deep.equal([400, true]);
    expect(tooLong.lines.find((r) => r.message === 'http.request.error')?.error_message).to.equal('Dashboard request refused: TOO_BIG');
    said.push(text(tooLong.lines));
    // the store fails, and its error repeats what it was given
    const failure = async (): Promise<never> => Promise.reject(Object.assign(new Error('duplicate key value'), { code: '23505', detail: `Key (title)=(${WORDS.title})` }));
    setDashboardRepository({ list: failure, findOpenable: failure, create: failure, saveVersion: failure, history: failure, findVersion: failure, remove: failure } as never);
    for (const call of calls) said.push(text((await linesOf(...call)).lines));
    // a body that is no JSON
    said.push(text((await linesOf('POST', '', new RawBody(`{"definition":{"title":"${WORDS.title}"`))).lines));
    for (const [n, lines] of said.entries()) {
      expect(lines.length, 'something was written').to.be.greaterThan(50);
      for (const [what, word] of Object.entries({ ...WORDS, number: '4242' })) {
        const at = lines.indexOf(word.toLowerCase());
        expect(at, `${what} in call ${String(n)}: ${lines.slice(Math.max(0, at - 200), at + 80)}`).to.equal(-1);
      }
    }
  });

  it('do not say how long an answer took that depends on a key: neither the request nor its call', async () => {
    const timed = async (method: string, path: string, body?: unknown): Promise<unknown[]> => {
      const { got, lines } = await linesOf(method, path, body);
      expect(got.status, got.text).to.equal(200);
      const ends = lines.filter((r) => ['http.request.end', 'upstream.call.end'].includes(String(r.message)));
      expect(ends).to.have.length(2);
      return ends.map((r) => 'duration_ms' in r || 'duration_ms' in (r.metadata ?? {}));
    };
    const results = (...tiles: string[]): [string, string, unknown] => ['POST', `/${DASHBOARD}/results`, { version: 3, timezone: 'UTC', tiles }];
    expect(await timed(...results('t1')), 'by a value').to.deep.equal([true, true]);
    expect(await timed(...results('t2')), 'inside a container').to.deep.equal([false, false]);
    expect(await timed(...results('t1', 't2'))).to.deep.equal([false, false]);
    expect(await timed('GET', `/${DASHBOARD}?timezone=UTC`)).to.deep.equal([false, false]);
    expect(await timed('POST', `/${DASHBOARD}/take-out-unseen`, { version: 3, shareRevision: 0 }), 'what somebody can see').to.deep.equal([false, false]);
    const [first, second] = twoTiles().tiles as Array<Record<string, unknown>>;
    setDashboardRepository(oneDashboard(dashboard({ definition: readStored({ ...twoTiles(), tiles: [first, { ...second, type: 'map' }] }) })));
    expect(await timed('GET', `/${DASHBOARD}?timezone=UTC`), 'a key that only a tile of a newer version uses').to.deep.equal([false, false]);
    expect(await timed('POST', '/preview', { definition: {}, timezone: 'UTC' }), 'read by nobody yet').to.deep.equal([false, false]);
    expect(await timed('GET', '/capabilities')).to.deep.equal([true, true]);
  });

  it('say who made, saved and deleted which dashboard, and who asked for one that is not theirs', async () => {
    const definition = twoTiles();
    const said = async (method: string, path: string, body?: unknown): Promise<unknown[]> => {
      const { lines } = await linesOf(method, path, body);
      for (const r of lines.filter((l) => String(l.message).startsWith('dashboard.'))) expect(r.actor).to.not.equal(undefined);
      return audits(lines);
    };
    const target = DASHBOARD;
    expect(await said('POST', '', { definition })).to.deep.equal([{ event: 'dashboard.create', target, outcome: 'success', version: 3, origin: 'page' }]);
    expect(await said('PUT', `/${DASHBOARD}`, { version: 3, shareRevision: 0, definition })).to.deep.equal([{ event: 'dashboard.save', target, outcome: 'success', version: 4, origin: 'page' }]);
    expect(await said('POST', `/${DASHBOARD}/restore`, { version: 3, shareRevision: 0, restore: 1 })).to.deep.equal([{ event: 'dashboard.restore', target, outcome: 'success', version: 4 }]);
    expect(await said('GET', `/${DASHBOARD}/versions`), 'nor is reading its history').to.deep.equal([]);
    expect(await said('POST', `/${DASHBOARD}/snapshots`, { version: 3, timezone: 'UTC' }), 'no report was made').to.deep.equal([]);
    api.answer = () => ({ status: 201, body: { id: 'report-1', onlyForMaker: [] } });
    expect(await said('POST', `/${DASHBOARD}/snapshots`, { version: 3, timezone: 'UTC' })).to.deep.equal([{ event: 'dashboard.snapshot', target, outcome: 'success', version: 3 }]);
    expect(await said('DELETE', `/${DASHBOARD}`)).to.deep.equal([{ event: 'dashboard.delete', target, outcome: 'success' }]);
    expect(await said('GET', `/${DASHBOARD}?timezone=UTC`), 'reading one’s own is no event').to.deep.equal([]);
    const refused = (event: string): unknown[] => [{ event, target: GONE, outcome: 'failure', reason: 'not_found' }];
    expect(await said('GET', `/${GONE}?timezone=UTC`)).to.deep.equal(refused('dashboard.open'));
    expect(await said('POST', `/${GONE}/results`, { version: 3, timezone: 'UTC', tiles: ['t1'] })).to.deep.equal(refused('dashboard.open'));
    expect(await said('POST', `/${GONE}/snapshots`, { version: 3, timezone: 'UTC' })).to.deep.equal(refused('dashboard.snapshot'));
    expect(await said('PUT', `/${GONE}`, { version: 3, shareRevision: 0, definition })).to.deep.equal(refused('dashboard.save'));
    expect(await said('GET', `/${GONE}/versions`)).to.deep.equal(refused('dashboard.open'));
    expect(await said('POST', `/${GONE}/restore`, { version: 3, shareRevision: 0, restore: 1 })).to.deep.equal(refused('dashboard.restore'));
    expect(await said('DELETE', `/${GONE}`)).to.deep.equal(refused('dashboard.delete'));
    expect(await said('GET', `/${ADA}x?timezone=UTC`), 'what is no id is not repeated').to.deep.equal([{ event: 'dashboard.open', target: null, outcome: 'failure', reason: 'invalid_id' }]);
    expect(await said('PUT', `/${DASHBOARD}`, { version: 1, shareRevision: 0, definition }), 'a conflict decides nothing about access').to.deep.equal([]);
  });

  it('say nothing of a create sent again with its key: it made nothing, and the person gets the dashboard of the first time', async () => {
    const d = dashboard();
    setDashboardRepository({ ...oneDashboard(), create: async () => ({ ...d, repeated: true }) } as never);
    const { got, lines } = await linesOf('POST', '', { definition: twoTiles() });
    expect([got.status, got.body.id]).to.deep.equal([201, DASHBOARD]);
    expect(got.body.repeated, 'the person is told that it was there already').to.equal(true);
    expect(audits(lines)).to.deep.equal([]);
    setDashboardRepository(oneDashboard() as never);
    const first = await linesOf('POST', '', { definition: twoTiles() });
    expect(first.got.body, 'said of a repeat alone').to.not.have.property('repeated');
  });

  it('say of a copy that was written and then not given that it was, with its id, and once of the one that was given', async () => {
    const written = '64f0c0ffee00000000000013';
    const d = dashboard();
    let looks: number;
    /** On a server that holds nothing: a copy is written, access is looked at again, and it is opened or taken back. */
    const store = (stillTheirs: boolean, settle: () => Promise<unknown>): void => {
      looks = 0;
      setDashboardRepository({
        ...oneDashboard(),
        findOpenable: async () => (++looks === 1 || stillTheirs ? { relation: 'owner', dashboard: d } : null),
        holdOpenable: async () => d.version,
        create: async () => ({ ...d, _id: written, version: 1, pending: true }),
        settle,
      } as never);
    };
    const said = async (): Promise<unknown[]> => {
      const { got, lines } = await linesOf('POST', `/${DASHBOARD}/copy`, { version: 3 });
      return [got.status, ...audits(lines)];
    };
    const breaks = async (): Promise<never> => Promise.reject(new Error('the store does not answer'));
    const failed = (reason: string): unknown => ({ event: 'dashboard.create', target: written, outcome: 'failure', reason });
    const notTheirs = { event: 'dashboard.open', target: DASHBOARD, outcome: 'failure', reason: 'not_found' };
    store(true, async () => 'opened');
    expect(await said()).to.deep.equal([201, { event: 'dashboard.create', target: written, outcome: 'success', version: 1, origin: 'copy' }]);
    store(true, async () => 'was-open');
    expect(await said(), 'said by the request that opened it').to.deep.equal([201]);
    store(false, async () => null);
    expect(await said()).to.deep.equal([404, failed('access_ended'), notTheirs]);
    store(false, breaks);
    expect(await said(), 'nobody sees it, deleted or not').to.deep.equal([404, failed('access_ended'), notTheirs]);
    store(true, breaks);
    expect(await said(), 'it can have been opened: the answer was lost').to.deep.equal([500, failed('not_confirmed')]);
  });

  it('say who shared, unshared and stopped, with how many people, and no word; the notices say neither a title nor a name', async () => {
    const reader = '64f0c0ffee0000000000000f';
    const shares = [{ principal: { type: 'user' as const, id: reader }, sharedBy: ADA, sharedAt: new Date() }];
    const of = '64f0c0ffee00000000000012';
    setDashboardRepository({
      ...oneDashboard(),
      setShares: async (who: { userId: string }, id: string) => (id === DASHBOARD && who.userId === ADA ? dashboard({ shares }) : null),
      unshareAll: async (_org: string, id: string) => (id === DASHBOARD ? { ownerUserId: of, readers: 3 } : null),
    } as never);
    const told: unknown[] = [];
    resetNotifier();
    setNotifier(() => ({ emit: async (type: string, { recipientUserIds, data }: { recipientUserIds: string[]; data: Record<string, unknown> }) => (told.push([type, recipientUserIds, Object.keys(data)]), true) }) as never);
    const body = { version: 3, shareRevision: 0, people: [reader] };
    const all: LogRecord[] = [];
    const said = async (path: string, more?: object): Promise<unknown[]> => {
      const { lines } = await linesOf('POST', path, more);
      all.push(...lines);
      return audits(lines);
    };
    try {
      expect(await said(`/${DASHBOARD}/share`, body)).to.deep.equal([{ event: 'dashboard.share', target: DASHBOARD, outcome: 'success', version: 3 }]);
      expect(await said(`/${DASHBOARD}/unshare`, body)).to.deep.equal([{ event: 'dashboard.unshare', target: DASHBOARD, outcome: 'success' }]);
      expect(await said(`/${GONE}/share`, body)).to.deep.equal([{ event: 'dashboard.share', target: GONE, outcome: 'failure', reason: 'not_found' }]);
      (getUserRepository().getRoleSnapshot as sinon.SinonStub).resolves({ role: 'admin' });
      expect(await said(`/${DASHBOARD}/admin-unshare`)).to.deep.equal([{ event: 'dashboard.admin_unshare', target: DASHBOARD, outcome: 'success' }]);
      expect(await said(`/${GONE}/admin-unshare`)).to.deep.equal([{ event: 'dashboard.admin_unshare', target: GONE, outcome: 'failure', reason: 'not_found' }]);
      // Who reads it already is not told again.
      setDashboardRepository({ ...oneDashboard(dashboard({ shares })), setShares: async () => dashboard({ shares }) } as never);
      expect((await linesOf('POST', `/${DASHBOARD}/share`, body)).got.status).to.equal(200);
    } finally {
      resetNotifier();
    }
    expect(told).to.deep.equal([['dashboard.shared', [reader], ['dashboardId', 'bucket']], ['dashboard.sharingStopped', [of], ['dashboardId', 'bucket']]]);
    for (const word of [...Object.values(WORDS), reader]) expect(JSON.stringify(all), word).to.not.contain(word);
    for (const { title, message } of DASHBOARD_EVENTS) expect(`${title({} as never)} ${message({} as never)}`).to.not.contain('undefined');
  });

  it('say whether an answer had suggested it: by what the chat holds, never by what the request says', async () => {
    const suggestedIn = { conversationId: GONE, messageId: GONE, proposalId: 'dpr_1' };
    const definition = twoTiles();
    let row: Record<string, unknown> = {};
    setConversationRepository({
      findMessage: async (_chat: string, orgId: string) => (orgId === ORG ? { messageType: 'bot_response', ...row } : null),
      findById: async () => ({ orgId: ORG, userId: ADA }),
    } as never);
    const part = { type: 'dashboard_proposal', proposalId: 'dpr_1', definition };
    const origins = async (): Promise<unknown[]> => {
      const out: unknown[] = [];
      for (const [method, path, body] of [['POST', '', {}], ['PUT', `/${DASHBOARD}`, { version: 3, shareRevision: 0 }]] as const) {
        const { got, lines } = await linesOf(method, path, { ...body, definition, suggestedIn });
        expect(got.status, got.text).to.be.lessThan(300);
        expect(got.text, 'the answer does not say it').to.not.include('origin').and.not.include('dpr_1');
        out.push((audits(lines.filter((l) => l.outcome === 'success'))[0] as { origin?: string }).origin);
      }
      return out;
    };
    row = { requestedBy: ADA, parts: [part] };
    expect(await origins(), 'a new one').to.deep.equal(['proposal', 'page']);
    row = { requestedBy: ADA, parts: [{ ...part, dashboardId: DASHBOARD, baseVersion: 3 }] };
    expect(await origins(), 'a change of this one').to.deep.equal(['page', 'proposal']);
    row = { requestedBy: GONE, parts: [part] };
    expect(await origins(), "another person's").to.deep.equal(['page', 'page']);
    row = { requestedBy: ADA, parts: [{ ...part, definition: { ...definition, title: 'Other' } }] };
    expect(await origins(), 'other words').to.deep.equal(['page', 'page']);
    setConversationRepository({ findMessage: () => Promise.reject(new Error('store down')) } as never);
    expect(await origins(), 'a chat that cannot be read: saved all the same').to.deep.equal(['page', 'page']);
    const more = await linesOf('POST', '', { definition, suggestedIn: { ...suggestedIn, orgId: ORG } });
    expect(more.got.status, 'nothing else is taken').to.equal(400);
  });
});
