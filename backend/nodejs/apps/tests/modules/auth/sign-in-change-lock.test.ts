/**
 * A change to sign-in or mail holds the admin lock of every organization it reaches, from before it judges until its
 * write is stored, so another server process changing one of them waits. The lock here is the lease a single store
 * server uses; the stores themselves are covered by the lock's own tests.
 */
import { expect } from 'chai';
import { readFileSync } from 'fs';
import { join } from 'path';
import type { Response } from 'express';
import sinon from 'sinon';
import {
  afterSignInCheck,
  confirmSignInLock,
  oneSignInChangeAtATime,
  reportsLostSignInLock,
  setSignInChangeLock,
  signInChangeStored,
  signInLockTiming,
} from '../../../src/modules/auth/utils/signInChanges';
import {
  forEnumeratedOrg,
  getCurrentOrgId,
} from '../../../src/libs/context/orgContext';
import { setUserRepository } from '../../../src/libs/repositories/user';
import {
  ADMIN_LEASE_BUSY_MESSAGE,
  type UserRepository,
} from '../../../src/libs/repositories/user/types';
import { Logger } from '../../../src/libs/services/logger.service';
import { ServiceUnavailableError } from '../../../src/libs/errors/http.errors';

const pause = (ms: number): Promise<void> =>
  new Promise((r) => setTimeout(r, ms));

describe('sign-in changes hold the admin lock between server processes', () => {
  let log: string[];
  let lost: boolean;
  /** The store cannot answer about the lock; or it answers when this settles. */
  let broken: boolean;
  let answering: Promise<void>;
  const renewMs = signInLockTiming.renewMs;

  beforeEach(() => {
    log = [];
    lost = false;
    broken = false;
    answering = Promise.resolve();
    setUserRepository({
      withAdminLease: async (
        orgId: string,
        fn: (lease: { confirm(): Promise<boolean> }) => Promise<unknown>,
      ) => {
        log.push(`take ${orgId}`);
        try {
          return await fn({
            confirm: async () => {
              log.push(`confirm ${orgId}`);
              await answering;
              if (broken) throw new Error('the store cannot say');
              return !lost;
            },
          });
        } finally {
          log.push(`free ${orgId}`);
        }
      },
    } as unknown as UserRepository);
    setSignInChangeLock({
      rsAvailable: false,
      organizations: async (orgId) => [`${orgId}-below`, orgId],
    });
  });

  afterEach(() => {
    setSignInChangeLock();
    setUserRepository();
    signInLockTiming.renewMs = renewMs;
  });

  const takenAndFreed = (): string[] =>
    log.filter((l) => !l.startsWith('confirm'));

  for (const [when, during, warned] of [
    ['lost between the question and the end of the write', true, 1],
    ['held until the write ended', false, 0],
  ] as const)
    it(`logs the organization when the lock was ${when}: ${String(warned)} report`, async () => {
      const reported = sinon.stub(Logger.getInstance(), 'error');
      try {
        await oneSignInChangeAtATime(async () => {
          await confirmSignInLock();
          lost = during;
        }, 'org');
        await pause(0);
        const calls = reported
          .getCalls()
          .filter((c) => /was lost/.test(c.args[0]));
        // No request here, so no person and no route.
        expect(
          calls.map((c) => ({ ...(c.args[1] as object), at: 'then' })),
        ).to.deep.equal(
          warned
            ? [
                {
                  orgId: 'org',
                  userId: undefined,
                  at: 'then',
                  change: undefined,
                },
              ]
            : [],
        );
        expect(takenAndFreed()).to.include('free org');
      } finally {
        reported.restore();
      }
    });

  for (const [when, during, advised] of [
    ['was lost while the change was written', true, true],
    ['held', false, undefined],
  ] as const)
    it(`answers ${advised ? 'with' : 'without'} the request for a check when the lock ${when}`, async () => {
      const reported = sinon.stub(Logger.getInstance(), 'error');
      try {
        let sent: unknown;
        const res = {
          statusCode: 200,
          json(body: unknown) {
            sent = body;
            return this;
          },
        } as unknown as Response;
        const route = afterSignInCheck(
          async () => undefined,
          async (_req: unknown, answer: Response) => {
            lost = during;
            await signInChangeStored(answer);
            answer.json({ message: 'stored' });
          },
        );
        await new Promise<void>((resolve, reject) => {
          const request = {
            method: 'DELETE',
            baseUrl: '/x',
            path: '/y',
          } as never;
          reportsLostSignInLock(request, res, () => {
            // The person is known only after the marker has run.
            Object.assign(request, { user: { userId: 'person' } });
            forEnumeratedOrg('org', 'test', () =>
              Promise.resolve(route({}, res, reject)),
            ).then(() => resolve(), reject);
          });
        });
        expect(sent).to.deep.equal(
          advised
            ? { message: 'stored', signInCheckAdvised: true }
            : { message: 'stored' },
        );
        expect(reported.calledOnce).to.equal(during);
        if (during) {
          const [words, line] = reported.firstCall.args as unknown as [
            string,
            Record<string, string>,
          ];
          expect(words).to.match(
            /another sign-in change may have been saved at the same moment/,
          );
          expect(line).to.include({
            orgId: 'org',
            userId: 'person',
            change: 'DELETE /x/y',
          });
          expect(line.at).to.match(/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$/);
        }
      } finally {
        reported.restore();
      }
    });

  /** A route that writes and answers with `statusCode`, `meanwhile` happening between the question and the look. */
  const answered = async (statusCode: number, meanwhile: () => void) => {
    let sent: unknown;
    const res = {
      statusCode,
      json(body: unknown) {
        sent = body;
        return this;
      },
    } as unknown as Response;
    const route = afterSignInCheck(
      async () => undefined,
      async (_req: unknown, answer: Response) => {
        meanwhile();
        await signInChangeStored(answer);
        answer.json({ message: 'answered' });
      },
    );
    await new Promise<void>((resolve, reject) => {
      reportsLostSignInLock(
        { method: 'DELETE', baseUrl: '/x', path: '/y' } as never,
        res,
        () => {
          forEnumeratedOrg('org', 'test', () =>
            Promise.resolve(route({}, res, reject)),
          ).then(() => resolve(), reject);
        },
      );
    });
    return sent;
  };

  for (const [what, status, meanwhile, body] of [
    [
      'an answer that failed carries no request for a check, though the lock was lost',
      503,
      () => {
        lost = true;
      },
      { message: 'answered' },
    ],
    [
      'a lock the store cannot answer about after the write counts as lost',
      200,
      () => {
        broken = true;
      },
      { message: 'answered', signInCheckAdvised: true },
    ],
  ] as const)
    it(what, async () => {
      const reported = sinon.stub(Logger.getInstance(), 'error');
      try {
        expect(await answered(status, meanwhile)).to.deep.equal(body);
        expect(reported.calledOnce).to.equal(true);
      } finally {
        reported.restore();
      }
    });

  // A write reported as stored from outside the change's own context has not been looked at yet.
  it('does not let the next change in before the look at the lock that follows a write', async () => {
    let looked!: () => void;
    let answer!: Response;
    let written!: () => void;
    let end!: () => void;
    const wrote = new Promise<void>((resolve) => (written = resolve));
    const held = new Promise<void>((resolve) => (end = resolve));
    const route = afterSignInCheck(
      async () => undefined,
      async (_req: unknown, res: Response) => {
        answer = res;
        written();
        await held;
      },
    );
    const first = forEnumeratedOrg('org', 'test', () =>
      Promise.resolve(route({}, {} as unknown as Response, () => undefined)),
    );
    await wrote;
    answering = new Promise<void>((resolve) => (looked = resolve));
    await signInChangeStored(answer);
    const second = oneSignInChangeAtATime(async () => {
      log.push('second change');
    }, 'other');
    await pause(20);
    expect(log).to.not.include('second change');
    looked();
    await second;
    expect(log).to.include('second change');
    end();
    await first;
  });

  it('holds every organization the change reaches, in ascending order, until the change ends', async () => {
    await oneSignInChangeAtATime(async () => {
      log.push('judge and write');
    }, 'org');
    await pause(0);
    expect(takenAndFreed()).to.deep.equal([
      'take org',
      'take org-below',
      'judge and write',
      'free org-below',
      'free org',
    ]);
  });

  it('lets go once the write is stored, before what follows it', async () => {
    const res = {} as unknown as Response;
    const route = afterSignInCheck(
      async () => {
        log.push('check');
      },
      async () => {
        log.push('write');
        await signInChangeStored(res);
        await pause(0);
        log.push('reload');
      },
    );
    // The route reads the organization of its request; here the reach is what matters.
    setSignInChangeLock({
      rsAvailable: false,
      organizations: async () => ['org'],
    });
    let failed: unknown;
    await forEnumeratedOrg('org', 'auth-inheritance', () =>
      route({}, res, (error: unknown) => (failed = error)),
    );
    expect(failed).to.equal(undefined);
    expect(takenAndFreed()).to.deep.equal([
      'take org',
      'check',
      'write',
      'free org',
      'reload',
    ]);
  });

  it('writes nothing once the lock can no longer be relied on', async () => {
    let wrote = false;
    const change = oneSignInChangeAtATime(async () => {
      lost = true;
      await confirmSignInLock();
      wrote = true;
    }, 'org');
    const error = await change.then(
      () => undefined,
      (e: { statusCode?: number }) => e,
    );
    expect(error?.statusCode).to.equal(503);
    expect(wrote).to.equal(false);
  });

  it('says that nothing was changed when another server holds a lease it needs', async () => {
    setUserRepository({
      withAdminLease: () =>
        Promise.reject(new ServiceUnavailableError(ADMIN_LEASE_BUSY_MESSAGE)),
    } as unknown as UserRepository);
    let ran = false;
    const error = await oneSignInChangeAtATime(async () => {
      ran = true;
    }, 'org').then(
      () => undefined,
      (e: ServiceUnavailableError) => e,
    );
    expect(ran).to.equal(false);
    expect(error?.statusCode).to.equal(503);
    expect(error?.message)
      .to.include('nothing was changed')
      .and.include('Try again');
  });

  it('renews a held lock that would end by itself', async () => {
    signInLockTiming.renewMs = 5;
    await oneSignInChangeAtATime(() => pause(40), 'org');
    expect(log.filter((l) => l === 'confirm org').length).to.be.greaterThan(1);
  });

  // The store refuses a read made for no organization, so a renewal that lost the change's own would lose the lock.
  it("renews the lock as the change's own organization", async () => {
    signInLockTiming.renewMs = 5;
    const asked: (string | undefined)[] = [];
    setUserRepository({
      withAdminLease: (
        _orgId: string,
        fn: (lease: { confirm(): Promise<boolean> }) => Promise<unknown>,
      ) =>
        fn({
          confirm: () => {
            asked.push(getCurrentOrgId());
            return Promise.resolve(true);
          },
        }),
    } as unknown as UserRepository);
    await forEnumeratedOrg('org', 'test', () =>
      oneSignInChangeAtATime(() => pause(40)),
    );
    expect(asked.length).to.be.greaterThan(1);
    expect(new Set(asked)).to.deep.equal(new Set(['org']));
  });

  it('changes nothing where the organizations reached cannot be read, and the next change is not held up', async () => {
    setSignInChangeLock({
      rsAvailable: false,
      organizations: () => Promise.reject(new Error('unread')),
    });
    let ran = false;
    const refused = await oneSignInChangeAtATime(async () => {
      ran = true;
    }, 'org').then(
      () => false,
      () => true,
    );
    expect([refused, ran]).to.deep.equal([true, false]);
    setSignInChangeLock({
      rsAvailable: false,
      organizations: async (orgId) => [orgId],
    });
    await oneSignInChangeAtATime(async () => undefined, 'org');
  });

  it('is installed when the server starts', () => {
    const app = readFileSync(join(__dirname, '../../../src/app.ts'), 'utf8');
    expect(app).to.match(
      /setSignInChangeLock\(\{[^}]*rsAvailable[^}]*signInOrganizations/,
    );
  });
});
