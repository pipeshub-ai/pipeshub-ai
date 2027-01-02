/**
 * `underOrgAdminLock` on each store: changes to one organization take turns, each body runs once, and a change that
 * cannot get its turn answers 503 without running.
 */
import { expect } from 'chai';
import {
  ORG_ADMIN_LOCK_BUSY_MESSAGE,
  orgAdminLockTiming,
  underOrgAdminLock,
} from '../../../../src/modules/user_management/services/org-admin-lock';

const pause = (ms: number): Promise<void> =>
  new Promise((r) => setTimeout(r, ms));

export function orgAdminLockContract(store: {
  /** A new organization the lock can be taken on. */
  organization(): Promise<string>;
  inOrg<T>(orgId: string, fn: () => Promise<T>): Promise<T>;
  rsAvailable: boolean;
}): void {
  const under = <T>(orgId: string, body: () => Promise<T>): Promise<T> =>
    store.inOrg(orgId, () =>
      underOrgAdminLock([orgId], store.rsAvailable, body),
    );
  const waitMs = orgAdminLockTiming.waitMs;
  afterEach(() => {
    orgAdminLockTiming.waitMs = waitMs;
  });

  it('runs one body at a time and each once, however many ask together', async () => {
    const org = await store.organization();
    let inside = 0;
    let most = 0;
    let runs = 0;
    const answers = await Promise.all(
      Array.from({ length: 12 }, (_, i) =>
        under(org, async () => {
          runs += 1;
          most = Math.max(most, ++inside);
          await pause(15);
          inside -= 1;
          return i;
        }),
      ),
    );
    expect({ most, runs }).to.deep.equal({ most: 1, runs: 12 });
    expect(answers).to.deep.equal(Array.from({ length: 12 }, (_, i) => i));
  });

  it('hands on what the body throws, and lets the next one in', async () => {
    const org = await store.organization();
    const boom = new Error('refused by the check');
    const failed = await under(org, () => Promise.reject(boom)).catch(
      (e: unknown) => e,
    );
    expect(failed).to.equal(boom);
    expect(await under(org, async () => 'next')).to.equal('next');
  });

  it('answers 503 without running when the one ahead does not finish in time', async () => {
    const org = await store.organization();
    let release!: () => void;
    let entered!: () => void;
    const held = new Promise<void>((r) => (release = r));
    const holds = new Promise<void>((r) => (entered = r));
    const first = under(org, async () => {
      entered();
      await held;
    });
    await holds;
    orgAdminLockTiming.waitMs = 500;
    let ran = false;
    const refused = (await under(org, async () => {
      ran = true;
    }).catch((e: unknown) => e)) as { statusCode?: number; message: string };
    release();
    await first;
    expect(ran).to.equal(false);
    expect(refused.statusCode).to.equal(503);
    // A single MongoDB server keeps the admin lease's own wording, which its API description names.
    expect(refused.message).to.match(
      store.rsAvailable || process.env.DOC_STORE === 'postgres'
        ? new RegExp(ORG_ADMIN_LOCK_BUSY_MESSAGE.slice(0, 40))
        : /^Another administrator change/,
    );
  });
}
