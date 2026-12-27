/**
 * A session's start and end are measured by one clock, on every API instance and with every store: on a real store, with the
 * real rows, session check, refresh and token, on two instances that each took their own reading of the clock.
 */
import { appendFileSync } from 'node:fs';
import { expect } from 'chai';
import bcrypt from 'bcryptjs';
import jwt from 'jsonwebtoken';
import { getActivityRepository } from '../../../src/libs/repositories/activity';
import { getCredentialRepository, setCredentialRepository, type CredentialDto, type CredentialRepository } from '../../../src/libs/repositories/credential';
import { getUserRepository } from '../../../src/libs/repositories/user';
import { SERVICE_UNAVAILABLE_MESSAGE } from '../../../src/libs/errors/backend-error';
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
import type { SessionData } from '../../../src/modules/auth/services/session.service';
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

/** Passwords are kept differently from store to store; the sign-ins of this suite read theirs from memory. */
function memoryCredentials(): Pick<CredentialRepository, 'find' | 'savePassword' | 'reserveAttempt' | 'releaseAttempt'> {
  const rows = new Map<string, CredentialDto>();
  const key = (userId: string, orgId: string): string => `${orgId}:${userId}`;
  return {
    find: async (userId, orgId) => rows.get(key(userId, orgId)) ?? null,
    savePassword: async (userId, orgId, hashedPassword) => {
      rows.set(key(userId, orgId), { userId, orgId, hashedPassword, wrongCredentialCount: 0, isBlocked: false } as CredentialDto);
    },
    reserveAttempt: async (userId, orgId) => rows.get(key(userId, orgId)) ?? null,
    releaseAttempt: async () => undefined,
  };
}

type Person = Awaited<ReturnType<ClockWorld['person']>>;
/** How long an instance waits before the store reads its time, and after it, in one reading. */
type Wait = { before?: number; after?: number };

export function describeSessionEndingClock(store: string, world: () => ClockWorld): void {
  describe(`a session's start and end are measured by one clock (${store})`, function () {
    this.timeout(60_000);
    const marks = new Map<string, string>();

    before(() => {
      setCredentialRepository(memoryCredentials() as never);
      setSessionEndedReader(async (key) => marks.get(key) ?? null);
      setSessionEndedWriter(async (key, value) => void marks.set(key, value));
    });
    after(() => {
      setCredentialRepository();
      setSessionEndedReader();
      setSessionEndedWriter();
      setSessionClockSource();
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

    describe('a sign-in begins before its first credential is checked', () => {
      const PASSWORD = 'Correct#Horse1';
      type Step = { allowedMethods: { type: string }[] };
      const STEP: Step = { allowedMethods: [{ type: 'password' }] };
      const CODE: Step = { allowedMethods: [{ type: 'otp' }] };
      const saved = (p: Person): Promise<void> =>
        inOrg(p.orgId, () => getUserRepository().setRole(p.orgId, p.userId, 'admin'), p.userId);
      const setPassword = (p: Person, password: string): Promise<unknown> =>
        inOrg(p.orgId, async () => getCredentialRepository().savePassword(p.userId, p.orgId, await bcrypt.hash(password, 4), 'ip'), p.userId);

      /** An administrator with a password who signs in through the controller; `meanwhile` happens at the place named. */
      const attempt = (
        p: Person,
        sessionInfo: SessionData,
        meanwhile?: { afterCheck?: () => Promise<void>; password?: string },
        method = 'password',
        used: string[] = [],
      ) =>
        inOrg(p.orgId, async () => {
          const answer: { body?: Record<string, unknown> } = {};
          const res = {
            status: () => res,
            json: (body: Record<string, unknown>) => { answer.body = body; return res; },
          };
          const controller = Object.create(UserAccountController.prototype) as Record<string, unknown> & {
            authenticate(...args: unknown[]): Promise<void>;
          };
          Object.assign(controller, {
            config: { jwtSecret: SECRET, scopedJwtSecret: SECRET, frontendUrl: 'http://fe', cmBackend: 'http://cm' },
            logger: { info() {}, warn() {}, error() {}, debug() {} },
            sessions: rotation,
            // the account as the request reads it, before anything below happens to it
            iamService: {
              getUserByEmail: async (email: string) =>
                email === p.email
                  ? { statusCode: 200, data: { _id: p.userId, orgId: p.orgId, email, role: 'admin', hasLoggedIn: true } }
                  : { statusCode: 404 },
            },
            sessionService: {
              updateSession: async (s: SessionData) => void (stored = { ...s }),
              completeAuthentication: async () => {
                used.push('sign-in session');
                await meanwhile?.afterCheck?.();
              },
            },
          });
          if (method === 'otp') controller.authenticateWithOtp = async () => void used.push('code');
          let stored: SessionData | undefined;
          let refused: unknown;
          const body = { method, credentials: { password: meanwhile?.password ?? PASSWORD, otp: '123456' } };
          // each request reads its own copy of the sign-in session
          await controller.authenticate({ ip: 'ip', headers: {}, body, sessionInfo: { ...sessionInfo } }, res, (e: unknown) => { refused = e; });
          if (refused !== undefined) throw refused;
          return { body: answer.body, stored };
        }, p.userId);
      const session = (p: Person, steps: Step[]): SessionData =>
        ({ token: 't', userId: 'NOT_FOUND', email: p.email, orgId: p.orgId, currentStep: 0, authConfig: steps });
      const refusal = async (run: Promise<unknown>): Promise<string> => {
        try {
          return `answered ${JSON.stringify(await run)}`;
        } catch (error) {
          return (error as Error).message;
        }
      };
      const admin = async (): Promise<Person> => {
        const p = await world().person();
        await instance();
        await saved(p);
        await setPassword(p, PASSWORD);
        return p;
      };
      const EVENTS: Array<[string, string, (p: Person) => Promise<unknown>]> = [
        ['a role change', userActivitiesType.ROLE_CHANGED, (p) => inOrg(p.orgId, () => getUserRepository().setRole(p.orgId, p.userId, 'member'), p.userId)],
        ['a password change', userActivitiesType.PASSWORD_CHANGED, (p) => setPassword(p, 'Another#Horse2')],
        ['a sign-out', userActivitiesType.LOGOUT, async () => undefined],
        ['a removal and a new invitation', userActivitiesType.ACCOUNT_RESTORED, async () => undefined],
      ];

      it('signs in when nothing happens meanwhile, with the stored role, in one step and in two', async () => {
        const p = await admin();
        const one = await attempt(p, session(p, [STEP]));
        const { sst, role } = jwt.verify(String(one.body?.accessToken), SECRET) as { sst: number; role: string };
        expect(role).to.equal('admin');
        expect(await verdict(p, { access: String(one.body?.accessToken), refresh: String(one.body?.refreshToken), sst })).to.deep.equal(HOLDS);

        const first = await attempt(p, session(p, [STEP, CODE]));
        expect(first.body).to.include({ nextStep: 1 });
        await sleep(20);
        const last = await attempt(p, first.stored as SessionData, undefined, 'otp');
        const tokens = [last.body?.accessToken, last.body?.refreshToken].map((t) => jwt.decode(String(t)) as { sst: number });
        expect(tokens.map((t) => t.sst)).to.deep.equal([first.stored?.sst, first.stored?.sst]);
      });

      it('a sign-in whose first step carries no start: sign in again', async () => {
        const p = await admin();
        const first = await attempt(p, session(p, [STEP, CODE]));
        const { sst: _start, ...without } = first.stored as SessionData;
        expect(await refusal(attempt(p, without as SessionData, undefined, 'otp'))).to.equal(ENDED.api);
      });

      for (const [what, type, change] of EVENTS) {
        const happens = async (p: Person): Promise<void> => {
          await change(p);
          await end(p, type);
        };

        it(`${what} between the credential check and the token: sign in again`, async () => {
          const p = await admin();
          expect(await refusal(attempt(p, session(p, [STEP]), { afterCheck: () => happens(p) }))).to.equal(ENDED.api);
        });

        it(`${what} between two steps: sign in again`, async () => {
          const p = await admin();
          const first = await attempt(p, session(p, [STEP, CODE]));
          await happens(p);
          expect(await refusal(attempt(p, first.stored as SessionData, undefined, 'otp'))).to.equal(ENDED.api);
        });

        it(`${what} during a refresh: sign in again`, async () => {
          const p = await admin();
          const old = await signIn(p);
          await happens(p);
          expect(await refusal(signIn(p, old.sst))).to.equal(ENDED.api);
        });
      }

      it('before the credential is proven only the clock is read: the same answer for every address', async () => {
        const far = await admin();
        setSessionClockSource(async () => (await world().clock()) + 3_600_000); // an instance an hour ahead records this one
        await ensureSessionClock();
        await end(far, userActivitiesType.LOGOUT);
        const [just, never] = [await admin(), await admin()];
        await end(just, userActivitiesType.LOGOUT);
        const nobody = { ...never, email: 'nobody@example.com' };

        const repository = getActivityRepository();
        const read = repository.latestSessionEnding;
        let endingsRead = 0;
        repository.latestSessionEnding = function (...args) {
          endingsRead += 1;
          return read.apply(this, args);
        };
        try {
          const answers = [];
          for (const p of [far, just, never, nobody]) {
            const from = performance.now();
            answers.push(await refusal(attempt(never.email === p.email || p === nobody ? never : p, session(p, [STEP]), { password: 'Wrong#Horse1' })));
            expect(performance.now() - from).to.be.lessThan(1_500);
          }
          expect(new Set(answers).size, answers.join(' | ')).to.equal(1);
          expect(answers[0]).to.not.equal(SERVICE_UNAVAILABLE_MESSAGE);
          expect(endingsRead).to.equal(0);
          expect(await refusal(attempt(never, session(never, [STEP])))).to.match(/^answered/);
          expect(endingsRead).to.be.greaterThan(0);
        } finally {
          repository.latestSessionEnding = read;
        }
      });

      for (const method of ['password', 'otp']) {
        it(`a clock that cannot be read gives 503 to every address and uses nothing up; the same step passes later (${method})`, async () => {
          const p = await admin();
          const [info, used] = [session(p, [method === 'otp' ? CODE : STEP]), [] as string[]];
          setSessionClockSource(async () => { throw new Error('no store'); });
          expect(await refusal(attempt(p, info, undefined, method, used))).to.equal(SERVICE_UNAVAILABLE_MESSAGE);
          expect(await refusal(attempt(p, { ...info, email: 'nobody@example.com' }, undefined, method, used))).to.equal(SERVICE_UNAVAILABLE_MESSAGE);
          expect(used).to.deep.equal([]);
          await instance();
          expect((await attempt(p, info, undefined, method, used)).body?.accessToken).to.be.a('string');
          expect(used).to.deep.equal(method === 'otp' ? ['code', 'sign-in session'] : ['sign-in session']);
        });
      }

      for (const ahead of [0, 20, 500]) {
        it(`a role change recorded by an instance ${ahead} ms ahead, before the token: no session with the role read before`, async () => {
          const p = await admin();
          const change = async (): Promise<void> => {
            await inOrg(p.orgId, () => getUserRepository().setRole(p.orgId, p.userId, 'member'), p.userId);
            setSessionClockSource(async () => (await world().clock()) + ahead);
            await ensureSessionClock();
            await end(p, userActivitiesType.ROLE_CHANGED);
            await instance();
          };
          expect(await refusal(attempt(p, session(p, [STEP]), { afterCheck: change }))).to.equal(ENDED.api);
          // a session no credential check comes before, for an account read as administrator before the change
          await inOrg(p.orgId, () => getUserRepository().setRole(p.orgId, p.userId, 'admin'), p.userId);
          await change();
          const token = await inOrg(p.orgId, () => generateAuthToken({ _id: p.userId, orgId: p.orgId, email: p.email, role: 'admin' }, SECRET), p.userId);
          expect((jwt.verify(token, SECRET) as { role: string }).role).to.equal('member');
        });
      }

      // [the clock reading, milliseconds from the ending to the sign-in, whether the first try has to work]
      for (const [what, reading, gap, atOnce] of [
        ['a normal', {}, 0, false],
        ['a normal', {}, 250, true],
        ['a slow', { after: 400 }, 0, false],
        ['a slow', { after: 400 }, 250, false],
      ] as Array<[string, Wait, number, boolean]>) {
        it(`${gap} ms after a password change, with ${what} clock reading: signs in${atOnce ? '' : ', at worst at the second try'}`, async () => {
          let again = 0;
          for (let i = 0; i < 10; i++) {
            const p = await admin();
            await instance(reading);
            await end(p, userActivitiesType.PASSWORD_CHANGED);
            await sleep(gap);
            const first = await refusal(attempt(p, session(p, [STEP])));
            if (first.startsWith('answered')) continue;
            expect(first).to.equal(ENDED.api);
            again += 1;
            expect((await attempt(p, session(p, [STEP]))).body?.accessToken).to.be.a('string');
          }
          if (process.env.SESSION_CLOCK_OUT !== undefined) {
            appendFileSync(process.env.SESSION_CLOCK_OUT, `${JSON.stringify({ store, what, gap, again })}\n`);
          }
          if (atOnce) expect(again).to.equal(0);
        });
      }

      it('an ending far ahead: the refusal says to sign in again, not to try later', async () => {
        const p = await admin();
        setSessionClockSource(async () => (await world().clock()) + 3_600_000);
        await ensureSessionClock();
        await end(p, userActivitiesType.LOGOUT);
        await instance();
        expect(await refusal(attempt(p, session(p, [STEP])))).to.equal(ENDED.api);
      });

      it('an account removed between the credential check and the token gets none', async () => {
        const p = await admin();
        const removed = (): Promise<unknown> => inOrg(p.orgId, () => getUserRepository().markDeleted(p.orgId, p.userId), p.userId);
        expect(await refusal(attempt(p, session(p, [STEP]), { afterCheck: async () => void (await removed()) }))).to.equal('User not found');
      });

      it('a token carries the stored role, whatever the caller read', async () => {
        const p = await admin();
        await inOrg(p.orgId, () => getUserRepository().setRole(p.orgId, p.userId, 'member'), p.userId);
        const token = await inOrg(p.orgId, () => generateAuthToken({ _id: p.userId, orgId: p.orgId, email: p.email, role: 'admin' }, SECRET), p.userId);
        expect((jwt.verify(token, SECRET) as { role: string }).role).to.equal('member');
      });
    });
  });
}
