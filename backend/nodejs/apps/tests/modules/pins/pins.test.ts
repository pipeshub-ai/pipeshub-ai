import 'reflect-metadata';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { expect } from 'chai';
import sinon from 'sinon';
import { setDashboardRepository, type DashboardRepository } from '../../../src/libs/repositories/dashboard';
import { MAX_KEPT_PINS, MAX_PINS, setItemPinRepository, type PinnedItem } from '../../../src/libs/repositories/item-pin';
import { getUserRepository } from '../../../src/libs/repositories/user';
import { DashboardsFeature } from '../../../src/modules/dashboards/feature';
import { ANSWER_AFTER_MS } from '../../../src/modules/pins/services/pins.service';
import { captureLogRecords, newRequestId, recordsOf, type LogRecord } from '../../helpers/log-capture';
import { refusalOf, type Answer } from '../dashboards/support/dashboards-http';
import { ADA, as, ORG } from '../dashboards/support/fake-dashboards';
import { MemoryPins, PinsHttp, type FileState } from './support/pins-http';

const BOB = '64f0c0ffee0000000000000c';
const TITLE = 'Secret plan of Ada';
const AUTHORIZATION = 'Bearer the-token-of-the-person';
const [OPEN, CLOSED, GONE] = ['64f0c0ffee00000000000001', '64f0c0ffee00000000000002', '64f0c0ffee00000000000003'];

/** Dashboards in one of three states for everybody who asks; `down`: the store cannot be read. */
class Dashboards {
  states = new Map<string, 'open' | 'closed'>([[OPEN, 'open'], [CLOSED, 'closed']]);
  down = false;
  readonly repo = {
    findOpenableSummaries: async (_who: unknown, ids: string[]) => {
      if (this.down) throw new Error(`store down: ${TITLE}`);
      return ids.filter((id) => this.states.get(id) === 'open').map((id) => ({ _id: id, title: TITLE }));
    },
  } as unknown as DashboardRepository;
}

describe('pins API', () => {
  const api = new PinsHttp();
  const { connectors } = api;
  let pins: MemoryPins;
  let dashboards: Dashboards;
  let records: LogRecord[];

  before(() => api.start());
  after(() => api.stop());
  beforeEach(() => {
    records = captureLogRecords();
    sinon.stub(DashboardsFeature, 'isOn').resolves(true);
    sinon.stub(getUserRepository(), 'getAuthSnapshot').resolves({ role: 'member' } as never);
    setItemPinRepository((pins = new MemoryPins()));
    dashboards = new Dashboards();
    setDashboardRepository(dashboards.repo);
    connectors.files.clear();
    connectors.asked.length = 0;
    connectors.open = 'works';
  });
  afterEach(() => {
    sinon.restore();
    setItemPinRepository();
    setDashboardRepository();
  });

  const headers = (user: object = {}): Record<string, string> => ({ ...as(user as never), authorization: AUTHORIZATION });
  const call = (method: string, path: string, user: object = {}): Promise<Answer> => api.call(method, path, headers(user));
  const file = (id: string, state: FileState): void => void connectors.files.set(id, { state, name: `${TITLE} ${id}` });
  const keep = async (...items: PinnedItem[]): Promise<void> => {
    // hidden, so that a test can keep more than one can see
    for (const item of items) expect(await pins.pin({ orgId: ORG, userId: ADA }, item, { hidden: items, unread: [] })).to.be.an('object');
  };
  const ALL_SEEN = { hidden: [], unread: [] };
  const dashboard = (id: string): PinnedItem => ({ kind: 'dashboard', id });
  const artifact = (id: string): PinnedItem => ({ kind: 'artifact', id });
  const shown = async (): Promise<{ ids: string[]; incomplete: boolean }> => {
    const { status, body, text } = await call('GET', '');
    expect(status, text).to.equal(200);
    return { ids: body.items.map((i: PinnedItem) => i.id), incomplete: body.incomplete };
  };
  const kept = (): string[] => pins.rows.map((r) => r.id);

  describe('pinning', () => {
    it('an item that the person can open now, of either kind, and shows it with its title', async () => {
      file('f1', 'open');
      const d = await call('PUT', `/dashboard/${OPEN}`);
      const f = await call('PUT', '/artifact/f1');
      expect(d.body).to.deep.equal({ kind: 'dashboard', id: OPEN, title: TITLE, pinnedAt: '2026-05-01T10:00:01.000Z' });
      expect(f.body).to.deep.equal({ kind: 'artifact', id: 'f1', title: `${TITLE} f1`, artifactType: 'IMAGE', mimeType: 'image/png', pinnedAt: '2026-05-01T10:00:02.000Z' });
      expect((await call('GET', '')).body).to.deep.equal({ items: [f.body, d.body], incomplete: false });
      expect((await call('PUT', `/dashboard/${OPEN}`)).body, 'pinned again').to.deep.equal(d.body);
      expect((await call('DELETE', `/dashboard/${OPEN}`)).status).to.equal(204);
      expect(kept()).to.deep.equal(['f1']);
    });

    it('one that is closed, gone, of no kind or no id gets one answer, keeps nothing, and asks nobody whether it is there', async () => {
      file('closed', 'closed');
      file('gone', 'gone');
      const answers = new Set<string>();
      for (const item of [`dashboard/${CLOSED}`, `dashboard/${GONE}`, 'artifact/closed', 'artifact/gone', 'artifact/never', 'dashboard/nope', `dashboard/${OPEN.toUpperCase()}`, 'prompt/x', 'constructor/x', 'artifact/a%00b', 'artifact/..%2F..%2Finternal', `artifact/${'x'.repeat(129)}`]) {
        const got = await call('PUT', `/${item}`);
        expect(got.status, item).to.equal(404);
        answers.add(JSON.stringify(refusalOf(got)));
      }
      expect([...answers]).to.have.length(1);
      expect(kept()).to.deep.equal([]);
      expect(new Set(connectors.asked.map((a) => a.path))).to.deep.equal(new Set(['/api/v1/artifacts/open']));
      expect(new Set(connectors.asked.flatMap((a) => a.ids))).to.deep.equal(new Set(['closed', 'gone', 'never']));
    });

    it('takes nothing from a body: whoever it names, nothing is pinned for them', async () => {
      const got = await api.call('PUT', `/dashboard/${OPEN}`, headers(), { userId: BOB, orgId: ORG });
      expect(refusalOf(got)).to.include({ status: 400, code: 'VALIDATION_ERROR' });
      expect(kept()).to.deep.equal([]);
      expect((await api.call('PUT', `/dashboard/${OPEN}`, headers(), {})).status, 'an empty one is none').to.equal(200);
    });

    it('one that could not be checked is no refusal: 503, and nothing is pinned', async () => {
      file('f1', 'open');
      dashboards.down = true;
      const tries: Array<[string, typeof connectors.open]> = [
        ['artifact/f1', 'silent'],
        ['artifact/f1', { status: 503, body: { detail: 'The database is unreachable' } }],
        [`dashboard/${OPEN}`, 'works'],
      ];
      for (const [item, open] of tries) {
        connectors.open = open;
        const got = await call('PUT', `/${item}`);
        expect(got.status, item).to.equal(503);
        expect(got.text).to.not.contain(TITLE);
      }
      expect(kept()).to.deep.equal([]);
      dashboards.down = false;
      expect((await call('PUT', `/dashboard/${OPEN}`)).status, 'the other store is still away').to.equal(200);
    });

    it('a file without a name is pinned and shown without one', async () => {
      connectors.files.set('f1', { state: 'open', name: '' });
      expect((await call('PUT', '/artifact/f1')).body).to.include({ id: 'f1', title: '' });
      expect(await shown()).to.deep.equal({ ids: ['f1'], incomplete: false });
    });
  });

  describe(`at the limit of ${String(MAX_PINS)}`, () => {
    const many = (n: number): PinnedItem[] => Array.from({ length: n }, (_, i) => artifact(`f${String(i)}`));
    beforeEach(() => many(MAX_PINS).forEach((f) => file(f.id, 'open')));

    it('one more is refused with a reason while the person can open every pin', async () => {
      await keep(...many(MAX_PINS));
      const got = await call('PUT', `/dashboard/${OPEN}`);
      expect(refusalOf(got)).to.deep.include({ status: 409, reasonCode: 'too_many_pins' });
      expect(kept()).to.have.length(MAX_PINS).and.not.include(OPEN);
      expect((await call('PUT', '/artifact/f3')).status, 'one that is there already').to.equal(200);
    });

    it('nobody is stuck behind pins they cannot see', async () => {
      const hidden = many(MAX_PINS);
      hidden.forEach((f) => file(f.id, 'closed'));
      await keep(...hidden);
      expect(await shown()).to.deep.equal({ ids: [], incomplete: false });
      expect((await call('PUT', `/dashboard/${OPEN}`)).status).to.equal(200);
    });

    it('while the others cannot be read, one more is no refusal but "try again"', async () => {
      await keep(...many(MAX_PINS));
      connectors.open = 'silent';
      expect((await call('PUT', `/dashboard/${OPEN}`)).status).to.equal(503);
      expect(kept()).to.have.length(MAX_PINS).and.not.include(OPEN);
    });

    it('hidden pins count for nothing: they are kept, and shown beside the others when their items open again', async () => {
      const hidden = Array.from({ length: 30 }, (_, i) => artifact(`h${String(i)}`));
      hidden.forEach((f) => file(f.id, 'closed'));
      await keep(...hidden, ...many(MAX_PINS - 1));
      expect((await call('PUT', `/dashboard/${OPEN}`)).status).to.equal(200);
      expect((await call('PUT', '/artifact/f99')).status).to.equal(409);
      hidden.forEach((f) => file(f.id, 'open'));
      expect((await shown()).ids).to.have.length(MAX_PINS + 30);
      expect((await call('PUT', '/artifact/f99')).status).to.equal(409);
    });

    it('a hidden dashboard makes room as a hidden file does, whichever is older', async () => {
      for (const first of ['dashboard', 'artifact'] as const) {
        pins.rows = [];
        const files = Array.from({ length: MAX_KEPT_PINS - 1 }, (_, i) => artifact(`h${String(i)}`));
        await keep(...(first === 'dashboard' ? [dashboard(CLOSED), ...files] : [...files, dashboard(CLOSED)]));
        expect((await call('PUT', '/artifact/f1')).status).to.equal(200);
        expect(kept(), first).to.have.length(MAX_KEPT_PINS).and.include.members(first === 'dashboard' ? ['h0', 'f1'] : [CLOSED, 'h1', 'f1']).and.not.include(first === 'dashboard' ? CLOSED : 'h0');
      }
    });

    it('the connectors service takes every pin and the one being pinned in one question: raise both together', () => {
      const router = readFileSync(join(__dirname, '../../../../../python/app/connectors/api/artifacts_router.py'), 'utf8');
      expect(/^MAX_PINNED_ASKED = (\d+)$/m.exec(router)?.[1]).to.equal(String(MAX_KEPT_PINS + 1));
    });

    it(`at ${String(MAX_KEPT_PINS)} in all the oldest hidden pin makes room without a word, and none that could not be read`, async () => {
      const hidden = Array.from({ length: MAX_KEPT_PINS - 1 }, (_, i) => artifact(`h${String(i)}`));
      await keep(dashboard(OPEN), ...hidden);
      dashboards.down = true;
      const got = await call('PUT', '/artifact/f1');
      expect(got.status).to.equal(200);
      expect(got.text).to.not.include('h0');
      expect(kept()).to.have.length(MAX_KEPT_PINS).and.include.members([OPEN, 'f1', 'h1']).and.not.include('h0');
    });
  });

  describe('closed or deleted', () => {
    const FATES: readonly ['closed', 'gone'] = ['closed', 'gone'];
    /** Every answer of one life of a person's pins, in which only the fate of `x` differs from world to world. */
    const life = async (kind: PinnedItem['kind'], fate: 'closed' | 'gone', seed: number): Promise<unknown[]> => {
      let state = seed;
      const pick = (n: number): number => {
        state = (Math.imul(state, 1103515245) + 12345) & 0x7fffffff;
        return (state >>> 8) % n;
      };
      pins = new MemoryPins();
      setItemPinRepository(pins);
      connectors.files.clear();
      connectors.asked.length = 0;
      connectors.open = 'works';
      dashboards.down = false;
      dashboards.states = new Map([[OPEN, 'open']]);
      const x = kind === 'dashboard' ? CLOSED : 'x';
      const others = Array.from({ length: MAX_PINS + 20 }, (_, i) => `f${String(i)}`);
      others.forEach((id) => file(id, 'open'));
      const isNow = (now: FileState): void => {
        if (kind === 'artifact') file(x, now);
        else if (now === 'gone') dashboards.states.delete(x);
        else dashboards.states.set(x, now);
      };
      isNow('open');
      // near a limit, with `x` anywhere among the pins and a few more hidden ones
      const many = [...others.slice(0, [3, 98, 99, 100][seed % 4]), ...Array.from({ length: pick(2) * 98 }, (_, i) => `never-${String(i)}`)].map(artifact);
      many.splice(pick(many.length), 0, { kind, id: x });
      await keep(...many);
      const said: unknown[] = [];
      const say = async (method: string, path: string): Promise<{ status: number; text: string }> => {
        const { status, text, body } = await call(method, path);
        return { status, text: status < 400 ? text : JSON.stringify([body.error.code, body.error.message, body.error.reasonCode]) };
      };
      isNow(fate);
      for (let step = 0; step < 14; step += 1) {
        const y = others[pick(others.length)] as string;
        const at = pick(9);
        if (at === 0) file(y, 'closed');
        else if (at === 1) others.forEach((id) => file(id, 'open'));
        else if (at === 2) dashboards.down = !dashboards.down;
        else if (at === 3) connectors.open = connectors.open === 'works' ? { status: 503, body: {} } : 'works';
        else if (at === 4) said.push(await say('DELETE', `/${pick(2) ? `artifact/${y}` : `${kind}/${x}`}`));
        else if (at === 5) said.push(await say('PUT', `/${kind}/${x}`));
        else if (at === 6) said.push((await Promise.all([y, `f${String(MAX_PINS + pick(20))}`].map((id) => say('PUT', `/artifact/${id}`)))).map((a) => a.status).sort());
        else said.push(await say('PUT', `/artifact/${y}`));
        said.push(await say('GET', ''));
      }
      return [...said, connectors.asked.map(({ path, ids }) => [path, [...ids].sort()])];
    };

    it('no answer, now or later, at a limit or not, alone or two at once, with a store away or not, tells which became of an item', async () => {
      const statuses = new Set<number>();
      for (const kind of ['artifact', 'dashboard'] as const)
        for (let seed = 1; seed <= 8; seed += 1) {
          const [closed, gone] = [await life(kind, FATES[0], seed), await life(kind, FATES[1], seed)];
          expect(gone, `${kind}, seed ${String(seed)}`).to.deep.equal(closed);
          for (const a of (closed as ({ status?: number } | number)[]).flat()) statuses.add(typeof a === 'number' ? a : (a.status ?? 200));
        }
      expect([...statuses].sort(), 'the lives reach every answer').to.deep.equal([200, 204, 404, 409, 503]);
    }).timeout(60_000);

    it('a second hidden pin is still there when its item opens again, whatever became of the first', async () => {
      for (const kind of ['artifact', 'dashboard'] as const)
        for (const fate of FATES) {
          pins.rows = [];
          file('x', fate);
          dashboards.states = new Map(fate === 'closed' ? [[CLOSED, 'closed']] : []);
          const open = Array.from({ length: MAX_PINS - 1 }, (_, i) => artifact(`f${String(i)}`));
          [...open, artifact('y'), artifact('new')].forEach((f) => file(f.id, 'open'));
          await keep(artifact('y'), kind === 'artifact' ? artifact('x') : dashboard(CLOSED), ...open.slice(1));
          file('y', 'closed');
          await shown();
          expect((await call('PUT', '/artifact/new')).status).to.equal(200);
          file('y', 'open');
          expect((await shown()).ids, `${kind} ${fate}`).to.include('y');
        }
    });

    it('a list and a pin take the same time at least, however fast the stores are; taking one off waits for nothing', async () => {
      const timed = new PinsHttp();
      await timed.start(undefined, true, 200);
      const took = async (method: string, path: string): Promise<number> => {
        const from = performance.now();
        await timed.call(method, path, headers());
        return performance.now() - from;
      };
      for (const [method, path] of [['GET', ''], ['PUT', '/artifact/closed'], ['PUT', '/artifact/gone'], ['PUT', `/dashboard/${OPEN}`]] as const) expect(await took(method, path), `${method} ${path}`).to.be.at.least(199);
      expect(ANSWER_AFTER_MS).to.equal(500);
      await timed.stop();
    });
  });

  describe('the list', () => {
    it('leaves a closed item out and keeps its pin: it is back, in its place, once the item opens again', async () => {
      for (const id of ['f1', 'f2']) file(id, 'open');
      await keep(artifact('f1'), dashboard(OPEN), artifact('f2'));
      expect(await shown()).to.deep.equal({ ids: ['f2', OPEN, 'f1'], incomplete: false });
      file('f1', 'closed');
      dashboards.states.set(OPEN, 'closed');
      expect(await shown()).to.deep.equal({ ids: ['f2'], incomplete: false });
      expect(kept()).to.have.length(3);
      file('f1', 'open');
      dashboards.states.set(OPEN, 'open');
      expect(await shown()).to.deep.equal({ ids: ['f2', OPEN, 'f1'], incomplete: false });
    });

    it('a store that fails hides its pins, removes none and says that something may be missing; the other kind is shown', async () => {
      file('f1', 'open');
      await keep(dashboard(OPEN), dashboard(GONE), artifact('f1'), artifact('gone'));
      dashboards.down = true;
      expect(await shown()).to.deep.equal({ ids: ['f1'], incomplete: true });
      dashboards.down = false;
      for (const open of ['silent', { status: 503, body: {} }, { status: 404, body: { detail: 'User not found' } }, { status: 500, body: { open: [{ artifactId: 'f1', name: 'x' }] } }, { status: 200, body: {} }, { status: 200, body: [] }, { status: 200, body: { open: 'f1' } }] as const) {
        connectors.open = open;
        expect(await shown(), JSON.stringify(open)).to.deep.equal({ ids: [OPEN], incomplete: true });
      }
      connectors.open = 'works';
      expect(await shown()).to.deep.equal({ ids: ['f1', OPEN], incomplete: false });
      expect(kept()).to.deep.equal([OPEN, GONE, 'f1', 'gone']);
    });

    it('says so also to a person who has no pin of the kind that could not be read, as it is about the store and no pin', async () => {
      connectors.open = 'silent';
      expect(await shown()).to.deep.equal({ ids: [], incomplete: true });
    });

    it('a question that fails is not asked again, and one that hangs has an end', async () => {
      connectors.open = 'silent';
      await shown();
      expect(connectors.asked).to.have.length(1);
      const waits: number[] = [];
      sinon.stub(AbortSignal, 'timeout').callsFake((ms) => {
        waits.push(ms);
        return AbortSignal.abort(new DOMException('too long', 'TimeoutError'));
      });
      expect(await shown()).to.deep.equal({ ids: [], incomplete: true });
      expect(waits).to.deep.equal([5_000]);
    });

    it('a service that is not there is tried once', async () => {
      const refused = Object.assign(new TypeError('fetch failed'), { cause: Object.assign(new Error('refused'), { code: 'ECONNREFUSED' }) });
      const real = globalThis.fetch;
      let tried = 0;
      sinon.stub(globalThis, 'fetch').callsFake((url, init) => {
        if (typeof url !== 'string' || !url.endsWith('/artifacts/open')) return real(url, init);
        tried += 1;
        return Promise.reject(refused);
      });
      expect(await shown()).to.deep.equal({ ids: [], incomplete: true });
      expect(tried).to.equal(1);
    });

    it('shows no file that it did not ask for', async () => {
      await keep(artifact('f1'));
      connectors.open = { status: 200, body: { open: [{ artifactId: 'f2', name: 'x' }, null, 'f1', { name: 'x' }] } };
      expect(await shown()).to.deep.equal({ ids: [], incomplete: false });
    });

    it('asks each store one question as the person, however many pins there are and whatever became of them, also when there are none', async () => {
      const open = sinon.spy(dashboards.repo, 'findOpenableSummaries');
      for (const n of [0, 1, MAX_KEPT_PINS]) {
        pins.rows = [];
        const items = Array.from({ length: n }, (_, i) => artifact(`g${String(i)}`));
        await pins.pin({ orgId: ORG, userId: BOB }, artifact('of-bob'), ALL_SEEN);
        await keep(...items);
        connectors.asked.length = 0;
        open.resetHistory();
        await shown();
        expect(connectors.asked.map((a) => [a.path, a.authorization, [...a.ids].sort()])).to.deep.equal([['/api/v1/artifacts/open', AUTHORIZATION, items.map((i) => i.id).sort()]]);
        expect(open.callCount).to.equal(1);
      }
    });
  });

  it('taking one off answers the same for a pinned, a closed, a deleted and a never pinned item, and for no item', async () => {
    file('closed', 'closed');
    await keep(artifact('closed'), artifact('gone'));
    const said = new Set<string>();
    for (const item of ['artifact/closed', 'artifact/gone', 'artifact/never', `dashboard/${CLOSED}`, 'dashboard/nope', 'prompt/x']) {
      const { status, text } = await call('DELETE', `/${item}`);
      said.add(`${String(status)}${text}`);
    }
    expect([...said]).to.deep.equal(['204']);
    expect(kept()).to.deep.equal([]);
    expect(connectors.asked, 'nobody was asked').to.deep.equal([]);
  });

  it('no answer may be kept by a browser or a proxy, a refusal neither', async () => {
    for (const [method, path] of [['GET', ''], ['PUT', `/dashboard/${OPEN}`], ['PUT', '/prompt/x'], ['DELETE', `/dashboard/${OPEN}`]] as const)
      expect((await call(method, path)).headers['cache-control'], `${method} ${path}`).to.equal('no-store');
  });

  it('no log line holds a title, an item the request did not name or how many are closed or gone, whether it goes well or not', async () => {
    const [open, closed, failing, gone] = ['01', '02', '03', '04'].map((n) => `0b6f7d0e-5d0c-4f1c-9a53-1f2f3c4d5e${n}`) as [string, string, string, string];
    file(open, 'open');
    file(closed, 'closed');
    const words = [TITLE, open, closed, failing, gone, OPEN, CLOSED, GONE];
    for (const [down, answer] of [[false, 'works'], [true, { status: 503, body: { detail: TITLE } }], [false, { status: 200, body: {} }]] as const) {
      dashboards.down = down;
      connectors.open = answer;
      await keep(dashboard(OPEN), dashboard(CLOSED), dashboard(GONE), artifact(open), artifact(closed), artifact(failing), artifact(gone));
      for (const [method, path] of [['GET', ''], ['PUT', `/artifact/${open}`], ['PUT', `/artifact/${closed}`], ['PUT', `/artifact/${failing}`], ['PUT', `/dashboard/${CLOSED}`], ['DELETE', `/dashboard/${OPEN}`]] as const) {
        const id = newRequestId('pins');
        await api.call(method, path, { ...headers(), 'x-request-id': id });
        while (!recordsOf(records, id).some((r) => r.message === 'http.request.end')) await new Promise((r) => setImmediate(r));
        const lines = recordsOf(records, id);
        const text = JSON.stringify(lines, (_k, v: unknown) => (v instanceof Error ? Object.assign({}, v, { message: v.message, stack: v.stack, cause: (v as { cause?: unknown }).cause }) : v));
        // the error line of every route holds the path's own ids
        for (const word of words.filter((w) => !path.endsWith(w))) expect(text, `${method} ${path}`).to.not.contain(word);
        for (const line of lines.filter((l) => String(l.message).startsWith('pins.')))
          expect(Object.values(line.metadata ?? {}).filter((v) => typeof v === 'number')).to.deep.equal([]);
      }
    }
  });
});
