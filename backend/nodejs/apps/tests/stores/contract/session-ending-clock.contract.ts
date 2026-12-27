/**
 * A session's start and end are measured by one clock, on every API instance and with every store: on a real store, with the
 * real rows, session check, refresh and token, on two instances that each took their own reading of the clock.
 */
import { appendFileSync } from 'node:fs';
import { expect } from 'chai';
import jwt from 'jsonwebtoken';
import { getActivityRepository } from '../../../src/libs/repositories/activity';
import { getUserRepository } from '../../../src/libs/repositories/user';
import { deriveUserActionSecret } from '../../../src/libs/utils/jwtKeys';
import { ensureSessionClock, setSessionClockSource } from '../../../src/libs/utils/session-clock';
import {
  markerTime,
  sessionEndedKey,
  setSessionEndedReader,
  setSessionEndedWriter,
} from '../../../src/libs/utils/session-ended-marker';
import { findSessionRefusal } from '../../../src/libs/utils/user-session.utils';
import { userActivitiesType } from '../../../src/libs/utils/userActivities.utils';
import { UserAccountController } from '../../../src/modules/auth/controller/userAccount.controller';
import { SessionRotation } from '../../../src/modules/auth/session-rotation';
import { generateAuthToken } from '../../../src/modules/auth/utils/generateAuthToken';
import { inOrg } from '../pg-store-harness';

const SECRET = 'session-secret-for-sign-out-tests';
const ENDINGS = ['LOGOUT', 'PASSWORD CHANGED', 'ROLE CHANGED', 'ACCOUNT DISABLED'] as const;
const sleep = (ms: number): Promise<void> => new Promise((resolve) => setTimeout(resolve, ms));

export interface ClockWorld {
  /** An organisation with one member. */
  person(): Promise<{ orgId: string; userId: string; email: string }>;
  setDisabled(orgId: string, userId: string, disabled: boolean): Promise<void>;
  /** The store's own clock, read now. */
  clock(): Promise<number>;
}

type Person = Awaited<ReturnType<ClockWorld['person']>>;
/** How long an instance waits before the store reads its time, and after it, in one reading. */
type Wait = { before?: number; after?: number };

export function describeSessionEndingClock(store: string, world: () => ClockWorld): void {
  describe(`a session's start and end are measured by one clock (${store})`, function () {
    this.timeout(60_000);
    const marks = new Map<string, string>();

    before(() => {
      setSessionEndedReader(async (key) => marks.get(key) ?? null);
      setSessionEndedWriter(async (key, value) => void marks.set(key, value));
    });
    after(() => {
      setSessionEndedReader();
      setSessionEndedWriter();
      setSessionClockSource(async () => Date.now());
    });

    /** From here on the process is an API instance that starts now and reads the shared clock with these waits. */
    const instance = async ({ before: b = 0, after: a = 0 }: Wait = {}): Promise<void> => {
      setSessionClockSource(async () => {
        if (b > 0) await sleep(b);
        const now = await world().clock();
        if (a > 0) await sleep(a);
        return now;
      });
      await ensureSessionClock();
    };

    interface Session { access: string; refresh: string; sst: number }
    const rotation = new SessionRotation(() => SECRET);
    const signIn = (p: Person, start?: number): Promise<Session> =>
      inOrg(p.orgId, async () => {
        const access = await generateAuthToken({ _id: p.userId, orgId: p.orgId, email: p.email, role: 'member' }, SECRET, start);
        const { sst } = jwt.verify(access, SECRET) as { sst: number };
        const { refreshToken } = await rotation.start(p.userId, p.orgId, sst);
        return { access, refresh: refreshToken, sst };
      }, p.userId);
    const end = (p: Person, activityType: string): Promise<void> =>
      inOrg(p.orgId, () => getActivityRepository().record({ userId: p.userId, orgId: p.orgId, activityType, ipAddress: 'ip' }), p.userId);

    /** What the API's middleware, a refresh and the record the Python services read say of the session. */
    const verdict = async (p: Person, s: Session): Promise<{ api: string; refresh: string; marker: string }> => {
      const claims = jwt.verify(s.access, SECRET) as Record<string, unknown>;
      const api = await findSessionRefusal(claims, undefined as never);
      const presented = jwt.verify(s.refresh, deriveUserActionSecret(SECRET)) as Record<string, unknown>;
      const refresh = await inOrg(p.orgId, async () => {
        const controller = Object.create(UserAccountController.prototype) as {
          refuseIfSessionEnded(u: unknown, o: unknown, sst: unknown): Promise<void>;
        };
        try {
          await controller.refuseIfSessionEnded(presented.userId, presented.orgId, presented.sst);
          await rotation.rotate(s.refresh, presented as never);
          await generateAuthToken({ _id: p.userId, orgId: p.orgId, email: p.email, role: 'member' }, SECRET, presented.sst as number);
          return 'holds';
        } catch (error) {
          return (error as Error).message;
        }
      }, p.userId);
      const recorded = marks.get(sessionEndedKey(p.orgId, p.userId));
      const out = { api: api ?? 'holds', refresh, marker: markerTime(recorded) >= s.sst ? 'ended' : 'holds' };
      if (process.env.SESSION_CLOCK_OUT !== undefined) {
        const key = sessionEndedKey(p.orgId, p.userId);
        appendFileSync(process.env.SESSION_CLOCK_OUT, `${JSON.stringify({ store, access: s.access, key, recorded, ...out })}\n`);
      }
      return out;
    };
    const ENDED = { api: 'Session expired, please login again', refresh: 'Session expired, please login again', marker: 'ended' };
    const HOLDS = { api: 'holds', refresh: 'holds', marker: 'holds' };

    for (const type of ENDINGS) {
      for (const [what, start, ending] of [
        ['signed in on an instance with a slow clock reading', { before: 1500 }, {}],
        ['recorded on an instance with a slow clock reading', {}, { after: 1500 }],
        ['slow clock readings on both instances', { before: 1000 }, { after: 1000 }],
      ] as Array<[string, Wait, Wait]>) {
        it(`${type} comes after the sessions it ends: ${what}`, async () => {
          const p = await world().person();
          await instance(start);
          const session = await signIn(p);
          await sleep(200);
          await instance(ending);
          await end(p, type);
          expect(await verdict(p, session)).to.deep.equal(ENDED);
        });
      }

      it(`${type} comes after the sessions it ends: recorded on an instance whose slow clock reading was before the sign-in`, async () => {
        const p = await world().person();
        await instance({ after: 1500 });
        const session = await signIn(p, await world().clock()); // the other instance, whose reading is exact
        await sleep(200);
        await end(p, type);
        expect(await verdict(p, session)).to.deep.equal(ENDED);
      });

      for (const [what, ending, start] of [
        ['on instances with a quick clock reading', {}, {}],
        ['recorded on an instance with a slow clock reading', { before: 1000 }, {}],
        ['signed in on an instance with a slow clock reading', {}, { after: 1000 }],
      ] as Array<[string, Wait, Wait]>) {
        it(`a sign-in right after ${type} comes after it: ${what}`, async () => {
          const p = await world().person();
          await instance(ending);
          await end(p, type);
          await instance(start);
          expect(await verdict(p, await signIn(p))).to.deep.equal(HOLDS);
        });
      }
    }

    it('one instance: a password change comes after the earlier session and before the one it is answered with', async () => {
      const p = await world().person();
      await instance();
      for (let i = 0; i < 5; i++) {
        const old = await signIn(p);
        await end(p, userActivitiesType.PASSWORD_CHANGED);
        const fresh = await signIn(p);
        expect((await verdict(p, old)).api).to.equal(ENDED.api);
        expect(await verdict(p, fresh)).to.deep.equal(HOLDS);
      }
    });

    it('the time of a sign-in is not in the future on an instance with a slow clock reading', async () => {
      const p = await world().person();
      await instance({ after: 1000 });
      await end(p, userActivitiesType.LOGIN);
      const [active] = await inOrg(p.orgId, () => getActivityRepository().lastActive(p.orgId, [p.userId]), p.userId);
      expect(active?.at.getTime()).to.be.a('number').that.is.at.most(await world().clock());
    });

    it('a deactivated or removed account has no session, and enabling it again starts none', async () => {
      const p = await world().person();
      await instance({ before: 1500 });
      const session = await signIn(p);
      await instance();
      await world().setDisabled(p.orgId, p.userId, true);
      await end(p, userActivitiesType.ACCOUNT_DISABLED);
      expect((await verdict(p, session)).api).to.equal('This account is disabled');
      await world().setDisabled(p.orgId, p.userId, false);
      expect(await verdict(p, session)).to.deep.equal(ENDED);
      await inOrg(p.orgId, () => getUserRepository().markDeleted(p.orgId, p.userId), p.userId);
      expect((await verdict(p, session)).api).to.equal('User not found, please login again');
    });
  });
}
