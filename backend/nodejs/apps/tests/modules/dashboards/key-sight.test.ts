import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { setDashboardRepository, type DashboardDto } from '../../../src/libs/repositories/dashboard';
import { openDashboard } from '../../../src/libs/repositories/dashboard/definition';
import { checkStored, readStored } from '../../../src/modules/dashboards/contract/reader';
import { DashboardsFeature } from '../../../src/modules/dashboards/feature';
import { DashboardsHttp, refusalOf, type Answer, type Json, type TileAnswer } from './support/dashboards-http';
import { ADA, as, DASHBOARD, dashboard, stubPeople, twoTiles, WORDS } from './support/fake-dashboards';

const BOB = '64f0c0ffee0000000000000f';
const [OPEN, HIDDEN, PERSON] = ['container-open', WORDS.container, 'person-key-9'];

/** Tile t1 counts by a value, t2 by two containers and a person under `not`. */
const keyed = (): Json => ({
  ...twoTiles(),
  queries: {
    ...(twoTiles().queries as Json),
    keyed: { where: [{ container: { ids: [OPEN, HIDDEN] } }, { not: { any_of: [{ field: 'labels', in: ['x'] }, { person: { role: 'owner', ids: [PERSON] } }] } }] },
  },
});

describe('dashboards API: a key is sent only to somebody who can see what it names', () => {
  const api = new DashboardsHttp();
  /** What the asker can see now. */
  let seen: Set<string>;
  let stored: DashboardDto;
  let saveVersion: sinon.SinonStub;

  const describeAnswer = (definition: Json): Json => ({
    tiles: definition.tiles.map((t: Json) => ({ tile: t.id, type: t.type, status: 'ok', sentence: [{ text: 'words', kind: 'plain', key: HIDDEN }], namesNothingYouCanOpen: false, later: HIDDEN })),
    requests: [{ tiles: ['t1', 't2'], keyed: true, later: HIDDEN }],
    names: [OPEN, HIDDEN, PERSON]
      .filter((id) => JSON.stringify(definition.queries).includes(id))
      .map((id) => ({ kind: id === PERSON ? 'person' : 'container', id, name: seen.has(id) ? `Name of ${id}` : null })),
  });
  const use = (d: DashboardDto): void => {
    stored = d;
    saveVersion = sinon.stub().callsFake(async (_who: unknown, _id: string, _at: unknown, sent: unknown) => ({ ...stored, version: stored.version + 1, definition: checkStored(sent) }));
    setDashboardRepository({
      findOpenable: async (who: { userId: string; principals?: Array<{ id: string }> }, id: string) => (id === DASHBOARD && [ADA, BOB].includes(who.userId) ? openDashboard(stored, who.userId) : null),
      saveVersion, setShares: async () => stored, create: async () => stored,
    } as never);
  };
  before(() => api.start());
  after(() => api.stop());
  beforeEach(() => {
    sinon.stub(DashboardsFeature, 'isOn').resolves(true);
    stubPeople();
    seen = new Set([OPEN, HIDDEN, PERSON]);
    use(dashboard({ definition: readStored(keyed()) }));
    api.asked.length = 0;
    api.answer = ({ body }) => ({ body: describeAnswer(body.definition) });
  });
  afterEach(() => {
    sinon.restore();
    setDashboardRepository();
  });

  const open = (more: Json = {}): Promise<Answer> => api.call('GET', `/${DASHBOARD}?timezone=UTC`, as(more));
  const holdsNoKey = (got: Answer): void => {
    for (const key of [OPEN, HIDDEN, PERSON]) expect(got.text, key).to.not.contain(key);
  };

  it('an owner who sees everything it names gets the definition whole', async () => {
    const got = await open();
    expect([got.status, got.body.withheld, got.body.definition]).to.deep.equal([200, null, keyed()]);
  });

  it('one thing they cannot see, whichever: titles, words and rights, and no key at all', async () => {
    for (const hidden of [OPEN, HIDDEN, PERSON]) {
      seen = new Set([OPEN, HIDDEN, PERSON].filter((k) => k !== hidden));
      const got = await open();
      expect([got.status, got.body.withheld, got.body.relation], hidden).to.deep.equal([200, 'not_visible', 'owner']);
      holdsNoKey(got);
      expect(got.body.definition).to.not.have.property('queries');
      expect(got.body.definition.title).to.equal(WORDS.title);
      expect(got.body.definition.tiles.map((t: Json) => Object.keys(t))).to.deep.equal([['id', 'type', 'title', 'width'], ['id', 'type', 'title', 'width']]);
      expect(got.body.description.tiles[1].sentence).to.deep.equal([{ text: 'words', kind: 'plain' }]);
      expect(got.body).to.include({ version: 3, shareRevision: 0 });
      expect(got.body.readers).to.deep.equal([]);
    }
  });

  it('a key that only a tile of a newer version uses counts too', async () => {
    const [first, second] = keyed().tiles as Json[];
    use(dashboard({ definition: readStored({ ...keyed(), tiles: [first, { ...second, type: 'map' }] }) }));
    seen = new Set([OPEN, PERSON]);
    const got = await open();
    expect(got.body.withheld).to.equal('not_visible');
    holdsNoKey(got);
  });

  it('what the query service does not say is not taken for a yes', async () => {
    const whole = describeAnswer(keyed());
    const answers: Array<[string, TileAnswer]> = [
      ['away', { dropped: true }],
      ['failing', { status: 503, body: { detail: 'x' } }],
      ['too many', { status: 429, body: { detail: 'x', details: { reasonCode: 'too_many_requests' } } }],
      ['no names', { body: { ...whole, names: undefined } }],
      ['names of another form', { body: { ...whole, names: { [HIDDEN]: 'x' } } }],
      ['one missing', { body: { ...whole, names: whole.names.slice(1) } }],
      ['another kind', { body: { ...whole, names: whole.names.map((n: Json) => ({ ...n, kind: 'parent' })) } }],
      ['a name that is no text', { body: { ...whole, names: whole.names.map((n: Json) => ({ ...n, name: undefined })) } }],
    ];
    for (const [what, answer] of answers) {
      api.answer = () => answer;
      const got = await open();
      expect([got.status, got.body.withheld], what).to.deep.equal([200, 'unknown']);
      holdsNoKey(got);
    }
  });

  it('while nothing can be counted it opens with its titles, and says why there are no words', async () => {
    api.answer = () => ({ status: 503, body: { detail: 'secret host' } });
    const away = await open();
    expect([away.status, away.body.description, away.body.descriptionReason]).to.deep.equal([200, null, 'unavailable']);
    expect((await api.call('GET', `/${DASHBOARD}?timezone=UTC`, as({ userId: BOB }))).body).to.include({ relation: 'reader', description: null, descriptionReason: 'unavailable' });
    api.answer = () => ({ status: 401, body: { detail: 'No.' } });
    expect((await open()).status, 'a refusal of the person stays one').to.equal(401);
  });

  it('a token that may not read records gets no key', async () => {
    const got = await open({ isOAuth: true, principalKind: 'human', oauthScopes: ['dashboard:read'], tokenClass: 'oauth' });
    expect([got.status, got.body.withheld, api.asked.length]).to.deep.equal([200, 'unknown', 0]);
    holdsNoKey(got);
  });

  it('an answer for which nobody looked holds no key either: create, save, share, unshare', async () => {
    const people = { version: 3, shareRevision: 0, people: [BOB] };
    const answers = [
      await api.call('POST', '', { ...as(), 'idempotency-key': 'again' }, { definition: keyed() }),
      await api.call('PUT', `/${DASHBOARD}`, as(), { version: 3, shareRevision: 0, definition: keyed() }),
      await api.call('POST', `/${DASHBOARD}/share`, as(), people),
      await api.call('POST', `/${DASHBOARD}/unshare`, as(), people),
    ];
    expect(answers.map((a) => a.status)).to.deep.equal([201, 200, 200, 200]);
    for (const got of answers) {
      expect(got.body.withheld).to.equal('unknown');
      expect(got.body.definition.tiles.map((t: Json) => t.id), 'the ids that were given').to.deep.equal(['t1', 't2']);
      holdsNoKey(got);
    }
    use(dashboard({ definition: readStored({ ...twoTiles(), queries: { ...(twoTiles().queries as Json), keyed: { where: [] } } }) }));
    const plain = await api.call('POST', `/${DASHBOARD}/share`, as(), people);
    expect([plain.body.withheld, plain.body.definition.queries.keyed], 'one that names nothing has nothing to hide').to.deep.equal([null, { where: [] }]);
  });

  it('a dashboard this version cannot read is not shared: nobody was shown its words', async () => {
    use(dashboard({ definition: null }));
    const got = refusalOf(await api.call('POST', `/${DASHBOARD}/share`, as(), { version: 3, shareRevision: 0, people: [BOB] }));
    expect(got).to.include({ status: 409, reasonCode: 'newer_version' });
  });

  describe('taking out what they cannot open', () => {
    const takeOut = (more: Json = {}, who: Json = {}): Promise<Answer> => api.call('POST', `/${DASHBOARD}/take-out-unseen`, as(who), { version: 3, shareRevision: 0, ...more });

    it('puts the mark where the keys were, keeps the rest, and gives the definition whole', async () => {
      seen = new Set([OPEN]);
      const got = await takeOut();
      expect([got.status, got.body.withheld, got.body.version], got.text).to.deep.equal([200, null, 4]);
      const [, , expected, saved, confirmed] = saveVersion.args[0]!;
      expect([expected.version, expected.shareRevision, confirmed]).to.deep.equal([3, 0, false]);
      expect(saved).to.deep.equal({
        ...keyed(),
        queries: {
          ...(keyed().queries as Json),
          keyed: { where: [{ container: { ids: [OPEN], removed: true } }, { not: { any_of: [{ field: 'labels', in: ['x'] }, { person: { role: 'owner', removed: true } }] } }] },
        },
      });
      expect(got.body.definition).to.deep.equal(saved);
      expect(got.text).to.not.contain(HIDDEN).and.not.contain(PERSON);
    });

    it('takes nothing out when nobody can say what they see', async () => {
      for (const answer of [{ dropped: true }, { status: 503, body: {} }, { body: { ...describeAnswer(keyed()), names: [] } }] as TileAnswer[]) {
        api.answer = () => answer;
        expect((await takeOut()).status).to.equal(503);
      }
      expect(saveVersion.called).to.equal(false);
    });

    it('saves nothing when they can see everything', async () => {
      const got = await takeOut();
      expect([got.status, got.body.withheld, got.body.version]).to.deep.equal([200, null, 3]);
      expect(saveVersion.called).to.equal(false);
    });

    it('asks the owner first when others read it, and passes their yes on', async () => {
      seen = new Set([OPEN]);
      saveVersion.resolves({ unconfirmed: [{ tile: 't2', parts: ['query'] }], readers: 2 });
      const got = await takeOut();
      expect(refusalOf(got)).to.include({ status: 409, reasonCode: 'readers_see_changes' });
      expect(got.text).to.not.contain(HIDDEN).and.not.contain(PERSON);
      await takeOut({ confirmAudience: 0 });
      expect(saveVersion.args.map((a) => a[4])).to.deep.equal([false, true]);
    });

    it('is the owner’s alone, for the state they saw', async () => {
      const missing = refusalOf(await api.call('POST', '/64f0c0ffee0000000000dead/take-out-unseen', as(), { version: 3, shareRevision: 0 }));
      expect(missing.status).to.equal(404);
      expect(refusalOf(await takeOut({}, { userId: BOB })), 'a reader').to.deep.equal(missing);
      for (const old of [{ version: 2 }, { shareRevision: 1 }]) expect(refusalOf(await takeOut(old))).to.include({ status: 409, reasonCode: 'version_changed' });
      use(dashboard({ definition: null }));
      expect(refusalOf(await takeOut())).to.include({ status: 409, reasonCode: 'newer_version' });
      expect(saveVersion.called).to.equal(false);
    });
  });
});
