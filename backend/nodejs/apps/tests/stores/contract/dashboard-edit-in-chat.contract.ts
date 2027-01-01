/**
 * "Edit in chat" on a real store: who a chat turn is handed a dashboard for, and what saving its suggestion can overwrite.
 */
import { expect } from 'chai';
import sinon from 'sinon';
import { getDashboardRepository, setDashboardRepository } from '../../../src/libs/repositories/dashboard';
import { AuthMiddleware } from '../../../src/libs/middlewares/auth.middleware';
import { AuthTokenService } from '../../../src/libs/services/authtoken.service';
import { Logger } from '../../../src/libs/services/logger.service';
import { DashboardsFeature } from '../../../src/modules/dashboards/feature';
import { attachDashboard, attachedDashboardPayload } from '../../../src/modules/dashboards/middlewares/attach-dashboard.middleware';
import { DashboardsHttp, type Answer } from '../../modules/dashboards/support/dashboards-http';
import { definition } from './dashboard.contract';
import { bearer, SECRET, session, type Person, type RoutesWorld } from './dashboard-routes.contract';

const NONE = { status: 404, reason: 'dashboard_not_found' };

export function describeEditInChat(world: RoutesWorld): void {
  describe(`a dashboard that is changed in a chat, on a real ${world.store}`, function () {
    this.timeout(180_000);
    const api = new DashboardsHttp();
    const make = (owner: Person): Promise<string> =>
      world.as(owner, async () => {
        const made = await getDashboardRepository().create({ owner, definition: definition('Mine') });
        if (typeof made === 'string') throw new Error(made);
        return made._id;
      });
    const share = (owner: Person, id: string, shareRevision: number, to: { add?: Person; remove?: Person }): Promise<unknown> => {
      const one = (person?: Person) => (person === undefined ? undefined : [{ type: 'user' as const, id: person.userId }]);
      return world.as(owner, () =>
        getDashboardRepository().setShares(owner, id, { version: 1, shareRevision }, { add: one(to.add), remove: one(to.remove) }));
    };
    /** What a turn that names `id` is handed, or why it is refused. */
    const turn = (person: Person, id: unknown): Promise<unknown> =>
      world.as(person, () => new Promise((resolve) => {
        const res = { locals: {} };
        const req = { user: { ...person, tokenClass: 'session' }, headers: {}, body: { dashboardId: id } };
        void attachDashboard({ describe: () => Promise.reject(new Error('not asked')) }, true)(req as never, res as never, (error?: unknown) => {
          const { statusCode = 500, metadata } = (error ?? {}) as { statusCode?: number; metadata?: { reasonCode?: string } };
          resolve(error === undefined ? attachedDashboardPayload(res as never).dashboard : { status: statusCode, reason: metadata?.reasonCode });
        });
      }));
    const save = (person: Person, id: string, version: number, title: string, more: object = {}): Promise<Answer> =>
      api.call('PUT', `/${id}`, bearer(session(person)), { version, shareRevision: 0, definition: definition(title), ...more });

    before(async () => {
      await world.start();
      setDashboardRepository();
      await api.start(new AuthMiddleware(Logger.getInstance(), new AuthTokenService(SECRET, `${SECRET}-scoped`), () => ({}) as never));
    });
    after(async () => {
      await api.stop();
      await world.stop();
      setDashboardRepository();
    });
    beforeEach(() => {
      sinon.stub(DashboardsFeature, 'isOn').resolves(true);
      api.answer = () => ({ body: { tiles: [{ tile: 't1', status: 'ok', value: 7 }], requests: [] } });
    });
    afterEach(() => sinon.restore());

    it('is handed to its owner as it is saved now, and to anybody else it is the same as none', async () => {
      const orgId = await world.newOrg();
      const [owner, reader, admin] = [await world.newPerson(orgId), await world.newPerson(orgId), await world.newPerson(orgId, 'admin')];
      const stranger = await world.newPerson(await world.newOrg());
      const id = await make(owner);
      expect(await turn(owner, id)).to.deep.include({ id, version: 1 });
      await share(owner, id, 0, { add: reader });
      for (const [who, person] of Object.entries({ reader, admin, stranger })) expect(await turn(person, id), who).to.deep.equal(NONE);
      await share(owner, id, 1, { remove: reader });
      expect(await turn(reader, id), 'no longer a reader').to.deep.equal(NONE);
      expect((await save(owner, id, 1, 'Second', { shareRevision: 2 })).status).to.equal(200);
      const now = (await turn(owner, id)) as { version: number; definition: { title: string } };
      expect([now.version, now.definition.title]).to.deep.equal([2, 'Second']);
      expect((await api.call('DELETE', `/${id}`, bearer(session(owner)))).status).to.equal(204);
      expect(await turn(owner, id), 'deleted').to.deep.equal(NONE);
    });

    it('an id that is none is the same, whatever is in it', async () => {
      const owner = await world.newPerson(await world.newOrg());
      const id = await make(owner);
      for (const odd of ['x', '\u0000', `${id.slice(0, 23)}\u0000`, 'z'.repeat(64), ` ${id}`, `${id} `, '{"$ne":null}', "' OR 1=1 --", '\ud800', '0'.repeat(24), '../../x', id.slice(0, 12)])
        expect(await turn(owner, odd), JSON.stringify(odd)).to.deep.equal(NONE);
    });

    it('an account that is no longer in good standing is handed nothing, and saves nothing', async () => {
      for (const [state, become] of Object.entries(world.states)) {
        const owner = await world.newPerson(await world.newOrg());
        const id = await make(owner);
        await become(owner);
        // An organisation that is removed ends the session at sign-in, before a turn gets here.
        if (state !== 'of a removed organisation')
          expect(((await turn(owner, id)) as { status?: number }).status, state).to.be.oneOf([401, 403, 404]);
        expect((await save(owner, id, 1, 'After')).status, state).to.be.oneOf([401, 403]);
      }
    });

    it('a suggestion for a dashboard the person cannot change is saved over nothing', async () => {
      const orgId = await world.newOrg();
      const [owner, reader] = [await world.newPerson(orgId), await world.newPerson(orgId)];
      const stranger = await world.newPerson(await world.newOrg());
      const id = await make(owner);
      await share(owner, id, 0, { add: reader });
      const before = await world.stored();
      const suggestedIn = { conversationId: 'a'.repeat(24), messageId: 'b'.repeat(24), proposalId: 'dpr_1' };
      for (const [who, person] of Object.entries({ reader, stranger }))
        for (const version of [1, 2])
          expect((await save(person, id, version, 'Theirs', { shareRevision: 1, confirmAudience: 1, suggestedIn })).status, `${who} ${String(version)}`).to.equal(404);
      expect(await world.stored()).to.deep.equal(before);
    });

    it('the same suggestion saved many times at once, and once more after: one new version', async () => {
      const owner = await world.newPerson(await world.newOrg());
      const id = await make(owner);
      const answers = await Promise.all(Array.from({ length: 6 }, () => save(owner, id, 1, 'Changed')));
      expect(answers.map((a) => a.status).sort()).to.deep.equal([200, 409, 409, 409, 409, 409]);
      expect((await save(owner, id, 1, 'Changed')).status).to.equal(409);
      expect(((await turn(owner, id)) as { version: number }).version).to.equal(2);
      expect((await api.call('GET', `/${id}/versions`, bearer(session(owner)))).body.items).to.have.length(2);
    });
  });
}
