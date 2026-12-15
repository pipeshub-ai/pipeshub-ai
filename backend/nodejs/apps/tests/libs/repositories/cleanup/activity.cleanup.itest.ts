/** Activity clean-up: the trim keeps each person's newest live row per type; erasing a person removes their rows. */
import { expect } from 'chai';
import { createUserActivitiesTask } from '../../../../src/libs/services/janitor/user-activities.task';
import { contract, describeStores, runTask } from './stores';

const pause = () => new Promise((r) => setTimeout(r, 5));

describeStores('activity clean-up', (s) => {
  const { activity } = s.repos;

  /** The janitor's userActivities task to the end, every organisation; how many rows (would) go. `past`: the cutoff is a minute ahead. */
  const purge = async (opts: { dryRun: boolean; past?: boolean }): Promise<number> =>
    (await runTask(s, createUserActivitiesTask(), { dryRun: opts.dryRun, windows: { userActivitiesDays: opts.past === false ? 60_000 : -60_000 } })).deleted;
  const FUTURE = { past: true };

  /** u1: LOGIN, LOGOUT, LOGIN; u2: LOGIN; one attempt with no person. Two rows can go. */
  const seed = async (org: string) => {
    const [u1, u2] = [s.newId(), s.newId()];
    for (const [userId, activityType] of [[u1, 'LOGIN'], [u1, 'LOGOUT'], [u1, 'LOGIN'], [u2, 'LOGIN']] as const) {
      await activity.record({ orgId: org, userId, activityType, ipAddress: 'ip' });
      await pause();
    }
    await activity.record({ orgId: org, email: 'nobody@example.com', activityType: 'LOGIN ATTEMPT', ipAddress: 'ip' });
    return { u1, u2 };
  };

  contract(s, 'the userActivities task keeps each person newest live row per type, and counts the same in dry-run', async () => {
    const org = await s.newOrg();
    const { u1 } = await seed(org);
    const ending = await activity.latestSessionEnding(u1, org);
    expect(await purge({ dryRun: true, ...FUTURE })).to.be.at.least(2);
    expect(await s.raw.ids('activity', org)).to.have.length(5);
    await purge({ dryRun: false, ...FUTURE });
    expect(await s.raw.ids('activity', org)).to.have.length(3);
    expect((await activity.latestSessionEnding(u1, org))?._id).to.equal(ending?._id);
  });

  contract(s, 'the userActivities task leaves rows created after the cutoff', async () => {
    const org = await s.newOrg();
    await seed(org);
    await purge({ dryRun: false, past: false });
    expect(await s.raw.ids('activity', org)).to.have.length(5);
  });

  contract(s, 'the userActivities task trims a deleted organisation too', async () => {
    const deleted = await s.newOrg({ deleted: true });
    await seed(deleted);
    await purge({ dryRun: false, ...FUTURE });
    expect(await s.raw.ids('activity', deleted), 'rows of the deleted organisation').to.have.length(3);
  });

  contract(s, 'the primitives page by id past the cutoff, name the newest live rows and delete by id', async () => {
    const org = await s.newOrg();
    const { u1, u2 } = await seed(org);
    const cutoff = new Date(Date.now() + 60_000);
    const first = await activity.pageOlderThan(org, { cutoff, limit: 3 });
    const rest = await activity.pageOlderThan(org, { cutoff, after: first[2]!.id, limit: 3 });
    const rows = [...first, ...rest];
    expect(rows.map((r) => r.id)).to.deep.equal([...rows.map((r) => r.id)].sort()).and.to.have.length(5);
    expect(rows[4]).to.not.have.property('userId');
    const newest = await activity.newestLiveIds(org, [
      { userId: u1, activityType: 'LOGIN' },
      { userId: u1, activityType: 'LOGOUT' },
      { userId: u2, activityType: 'LOGIN' },
    ]);
    expect(newest.sort()).to.deep.equal([rows[1]!.id, rows[2]!.id, rows[3]!.id].sort());
    expect(await activity.deleteByIds(org, [rows[0]!.id, rows[4]!.id])).to.equal(2);
    expect(await activity.deleteByIds(await s.newOrg(), [rows[1]!.id])).to.equal(0);
    expect(await s.raw.ids('activity', org)).to.have.length(3);
  });

  contract(s, 'deleteForUser removes that person in that organisation only', async () => {
    const [org, other] = [await s.newOrg(), await s.newOrg()];
    const { u1, u2 } = await seed(org);
    await activity.record({ orgId: other, userId: u1, activityType: 'LOGIN', ipAddress: 'ip' });
    expect(await activity.deleteForUser(org, u1)).to.equal(3);
    expect(await s.raw.ids('activity', org)).to.have.length(2);
    expect(await s.raw.ids('activity', other)).to.have.length(1);
    expect(await activity.deleteForUser(org, u2)).to.equal(1);
    expect(await activity.deleteForUser(org, u1)).to.equal(0);
  });
});
