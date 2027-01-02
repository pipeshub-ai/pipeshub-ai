// Copyright (c) 2026 PipesHub Inc.
// Licensed under the PipesHub Enterprise License. See the LICENSE file in this
// ee folder. Free for development, testing and evaluation. Production use needs
// a PipesHub licence key.

/**
 * A shared dashboard in front of the real tile routes, over drawn worlds and five people of different rights: each reader is shown
 * the words and the numbers they would see had they made it themselves, and their copy names nothing they may not see. The routes
 * are those of the Python service (backend/python, tests/unit/modules/dashboards/tile_server.py), which this starts:
 *
 *   DASHBOARD_TILES_PYTHON=<python of backend/python> npm run test:dashboard-tiles
 *
 * DASHBOARD_SHARED_WORLDS asks for more worlds; a failure names its world, which DASHBOARD_SEED replays.
 */
import 'reflect-metadata';
import { spawn, type ChildProcess } from 'node:child_process';
import http from 'node:http';
import path from 'node:path';
import { createInterface } from 'node:readline';
import { expect } from 'chai';
import jwt from 'jsonwebtoken';
import sinon from 'sinon';
import { setDashboardRepository, type DashboardDto } from '../../../../src/libs/repositories/dashboard';
import { openDashboard } from '../../../../src/libs/repositories/dashboard/definition';
import { checkStored, readStored } from '../../../../src/modules/dashboards/contract/reader';
import { DashboardsFeature } from '../../../../src/modules/dashboards/feature';
import { RESULT_PARTS, RESULT_TILE_PARTS } from '../../../../src/ee/modules/dashboard-sharing/reader-form';
import { captureLogRecords, newRequestId, recordsOf } from '../../../helpers/log-capture';
import { keysOf } from './dashboard-sharing-routes.contract';
import { DashboardsHttp, type Answer, type Json } from '../../../modules/dashboards/support/dashboards-http';
import { as, DASHBOARD, dashboard, stubPeople } from '../../../modules/dashboards/support/fake-dashboards';

const WORLDS = Number(process.env.DASHBOARD_SHARED_WORLDS ?? 6);
const SEED = Number(process.env.DASHBOARD_SEED ?? 4100);
const TILES = '/api/v1/dashboard-tiles';
const COPY = '64f0c0ffee00000000000011';
/** What `at_random.py` draws beside the world: keys that name nothing. */
const NOTHING = ['no-such', 'r-none', 'nobody-1'];

interface World {
  data: Json;
  people: string[];
  org: string;
  canary: string;
  notShown: Record<string, [string, string][]>;
}

describe('shared dashboards in front of the real tile routes', function () {
  this.timeout(120_000 + 30_000 * WORLDS);
  const api = new DashboardsHttp();
  let service: ChildProcess;
  let port = 0;

  before(async () => {
    const python = process.env.DASHBOARD_TILES_PYTHON;
    if (!python) throw new Error('DASHBOARD_TILES_PYTHON must name the python of backend/python');
    service = spawn(python, ['-m', 'tests.unit.modules.dashboards.tile_server'], {
      cwd: path.resolve(__dirname, '../../../../../../python'),
      stdio: ['ignore', 'pipe', 'inherit'],
    });
    port = await new Promise<number>((resolve, reject) => {
      createInterface({ input: service.stdout! }).on('line', (line) => {
        if (line.startsWith('port ')) resolve(Number(line.slice(5)));
      });
      service.once('error', reject).once('exit', (code) => reject(new Error(`the tile routes ended with ${String(code)}`)));
    });
    await api.start();
  });
  after(async () => {
    await api.stop();
    service?.kill();
  });
  afterEach(() => {
    sinon.restore();
    setDashboardRepository();
  });

  const ask = (url: string, authorization?: string, body?: unknown): Promise<{ status: number; body: Json; retryAfter: number }> =>
    new Promise((resolve, reject) => {
      const headers = { 'content-type': 'application/json', ...(authorization ? { authorization } : {}) };
      const req = http.request(`http://127.0.0.1:${String(port)}${url}`, { method: body === undefined ? 'GET' : 'POST', headers }, (res) => {
        const chunks: Buffer[] = [];
        res.on('data', (c: Buffer) => chunks.push(c));
        res.on('end', () => resolve({ status: res.statusCode ?? 0, body: JSON.parse(Buffer.concat(chunks).toString()) as Json, retryAfter: Number(res.headers['retry-after'] ?? 1) }));
      });
      req.on('error', reject);
      req.end(body === undefined ? undefined : JSON.stringify(body));
    });
  /** How much one person may ask at once is not the matter here: asked again when it is said. */
  const answered = async (url: string, authorization?: string, body?: unknown): Promise<Json> => {
    for (;;) {
      const got = await ask(url, authorization, body);
      if (got.status === 200) return got.body;
      if (got.status !== 429) throw new Error(`${url}: ${String(got.status)} ${JSON.stringify(got.body)} for ${JSON.stringify(body)}`);
      await new Promise((resolve) => setTimeout(resolve, 1000 * got.retryAfter));
    }
  };

  const parts = (of: Json, names: readonly string[]): Json => Object.fromEntries(names.filter((n) => of[n] !== undefined).map((n) => [n, of[n]]));
  const sentence = (of: unknown): unknown => (of as Json[] | undefined)?.map((s) => parts(s, ['text', 'kind']));
  const words = (tiles: Json[]): unknown => tiles.map((t) => ({ tile: t.tile, status: t.status, sentence: sentence(t.sentence) }));
  /** What the page is given of an evaluation. */
  const results = (of: Json): Json => ({
    ...parts(of, RESULT_PARTS),
    tiles: (of.tiles as Json[]).map((t) => ({ ...parts(t, RESULT_TILE_PARTS), ...(t.sentence === undefined ? {} : { sentence: sentence(t.sentence) }) })),
  });
  /** Without the moment, and of a page mark its length: it is sealed anew each time. */
  const lasting = (of: unknown): unknown =>
    JSON.parse(JSON.stringify(of, (key, value: unknown) => (key === 'now' ? undefined : key === 'nextPageMark' && typeof value === 'string' ? value.length : value)));

  it(`shows each reader what they may see themselves, in words, numbers and their copy (${String(WORLDS)} worlds from ${String(SEED)})`, async () => {
    api.answer = async ({ path: url, headers, body }) => ({ body: await answered(url, headers.authorization, body) });
    const seen = { shown: 0, readersWithHiddenKeys: 0, marked: 0, unmarked: 0 };

    for (let seed = SEED; seed < SEED + WORLDS; seed += 1) {
      sinon.stub(DashboardsFeature, 'isOn').resolves(true);
      stubPeople();
      const sent: string[] = [];
      const lines = captureLogRecords((line) => sent.includes(line.request_id as string));
      const world = (await answered(`/world?seed=${String(seed)}`)) as unknown as World;
      const { people, canary } = world;
      const owner = people[seed % people.length]!;
      const accountOf = (who: string): string => `64f0c0ffee00000000000${String(people.indexOf(who)).padStart(3, '1')}`;
      // The queries under names that a reader must not be told.
      const data = JSON.parse(JSON.stringify(world.data).replace(/"([abcd])":\{"where"/g, '"secret_$1":{"where"').replace(/"query":"([abcd])"/g, '"query":"secret_$1"')) as Json;
      const shares = people.filter((p) => p !== owner).map((p) => ({ principal: { type: 'user' as const, id: accountOf(p) }, sharedBy: accountOf(owner), sharedAt: new Date() }));
      const original = dashboard({ ownerUserId: accountOf(owner), version: 1, definition: readStored(data), shares });
      const copies = new Map<string, Json>();
      const copyOf = (userId: string): DashboardDto => dashboard({ _id: COPY, ownerUserId: userId, version: 1, definition: readStored(copies.get(userId)!) });
      setDashboardRepository({
        findOpenable: async ({ userId }: { userId: string }, id: string) =>
          id !== COPY ? openDashboard(original, userId) : copies.has(userId) ? openDashboard(copyOf(userId), userId) : null,
        holdOpenable: async ({ userId }: { userId: string }) => (openDashboard(original, userId) ? original.version : null),
        create: async ({ owner: { userId }, definition }: { owner: { userId: string }; definition: Json }) => {
          const kept = { ...definition, tiles: (definition.tiles as Json[]).map((t, n) => ({ ...t, id: `t${String(n + 1)}` })) };
          checkStored(kept);
          copies.set(userId, kept);
          return copyOf(userId);
        },
      } as never);

      await Promise.all(
        people.map(async (who) => {
          const isReader = who !== owner;
          const where = `world ${String(seed)}, ${who}${isReader ? '' : ', the owner'}`;
          const authorization = `Bearer ${jwt.sign({ orgId: world.org, userId: who }, 'unchecked')}`;
          const asOwnRequest = (): Record<string, string> => {
            sent.push(newRequestId('shared-numbers'));
            return { ...as({ userId: accountOf(who) }), authorization, 'x-request-id': sent.at(-1)! };
          };
          const hidden = new Set(world.notShown[who]!.map((key) => key.join(' ')));
          const isHidden = ({ kind, id }: { kind: string; id: string }): boolean => hidden.has(`${kind} ${id}`);
          const named = keysOf(data.queries);
          const maySeeAll = named.every((k) => !isHidden(k) && !NOTHING.includes(k.id));
          /** One container has the canary in its key: whoever may open that one is told it. */
          const withoutTheirs = (text: string): string => (isHidden({ kind: 'container', id: `c-${canary}` }) ? text : text.replaceAll(`c-${canary}`, ''));
          const told = (answer: Answer, what: string): Answer => {
            expect(answer.status, `${where}, ${what}: ${answer.text.slice(0, 300)}`).to.be.oneOf([200, 201]);
            expect(withoutTheirs(answer.text), `${where}, ${what}: a record they cannot open`).to.not.contain(canary);
            if (isReader && what !== 'copy') expect(answer.text, `${where}, ${what}: the name of a query`).to.not.contain('secret_');
            return answer;
          };

          const own = await answered(`${TILES}/describe`, authorization, { definition: data, timezone: 'UTC' });
          const { body: opened, text } = told(await api.call('GET', `/${DASHBOARD}?timezone=UTC`, asOwnRequest()), 'open');
          expect(words(opened.description.tiles), where).to.deep.equal(words(own.tiles));
          if (isReader) expect([opened.description.names, opened.definition.queries], where).to.deep.equal([undefined, undefined]);
          else expect([opened.withheld, text.includes('"queries"')], where).to.deep.equal(maySeeAll ? [null, true] : ['not_visible', false]);
          if (isReader && !maySeeAll) seen.readersWithHiddenKeys += 1;

          for (const { tiles } of own.requests as { tiles: string[] }[]) {
            const theirs = await answered(`${TILES}/evaluate`, authorization, { definition: data, timezone: 'UTC', tiles });
            const got = told(await api.call('POST', `/${DASHBOARD}/results`, asOwnRequest(), { version: 1, timezone: 'UTC', tiles }), 'results').body as Json;
            expect(lasting(isReader ? got : results(got)), where).to.deep.equal(lasting(results(theirs)));
            seen.shown += (got.tiles as Json[]).filter((t) => t.value !== null && t.value !== undefined).length;
          }

          told(await api.call('POST', `/${DASHBOARD}/copy`, asOwnRequest(), { version: 1 }), 'copy');
          const copy = copies.get(accountOf(who))!;
          const kept = keysOf(copy.queries);
          expect(kept.filter(isHidden), `${where} copies a key they are not shown`).to.deep.equal([]);
          for (const { id } of named.filter(isHidden)) if (!kept.some((k) => k.id === id)) expect(JSON.stringify(copy.queries), where).to.not.contain(`"${id}"`);
          const described = await answered(`${TILES}/describe`, authorization, { definition: copy, timezone: 'UTC' });
          for (const { tiles } of described.requests as { tiles: string[] }[]) {
            const counted = (await answered(`${TILES}/evaluate`, authorization, { definition: copy, timezone: 'UTC', tiles })).tiles as Json[];
            for (const [n, id] of tiles.entries()) {
              const t = counted[n]!;
              const query = (copy.tiles as Json[]).find((c) => c.id === id)!.query as string;
              if (JSON.stringify((copy.queries as Json)[query]).includes('"removed":true')) {
                seen.marked += 1;
                expect([t.value ?? null, t.total ?? null, t.rows ?? [], t.groups ?? []], `${where}, ${id}: ${JSON.stringify(t)}`).to.deep.equal([null, null, [], []]);
                expect(t.status, where).to.not.be.oneOf(['ok', 'exact']);
              } else {
                // Alone, since the original may name a key where the copy has the mark, and is then answered in other groups.
                const alone = await answered(`${TILES}/evaluate`, authorization, { definition: data, timezone: 'UTC', tiles: [id] });
                seen.unmarked += 1;
                expect(lasting(t), `${where}, ${id}`).to.deep.equal(lasting((alone.tiles as Json[])[0]));
              }
            }
          }
        }),
      );
      const secrets = [canary, 'secret_', ...keysOf(data.queries).map((k) => k.id).filter((id) => id.length > 5 && !people.includes(id))];
      for (const id of sent) expect(recordsOf(lines, id), `world ${String(seed)}, the lines of ${id}`).to.not.be.empty;
      for (const line of lines.map((l) => JSON.stringify(l))) for (const s of secrets) expect(line, `world ${String(seed)}, a line of the log`).to.not.contain(s);
      sinon.restore();
    }
    // Drawn worlds that show nothing and hide nothing would prove nothing.
    if (WORLDS >= 5) for (const [what, n] of Object.entries(seen)) expect(n, what).to.be.greaterThan(0);
  });
});
