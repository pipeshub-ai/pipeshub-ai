/** Account and group clean-up: removed accounts (service accounts too) and deleted custom groups come due for purge. */
import { expect } from 'chai';
import { contract, describeStores, uniq } from './stores';

describeStores('user and group clean-up', (s) => {
  const { users, groups } = s.repos;
  const later = () => new Date(Date.now() + 60_000);

  contract(s, 'users.listPurgeDue lists removed accounts of the org due by the cutoff, oldest first, service accounts too', async () => {
    const [org, other] = [await s.newOrg(), await s.newOrg()];
    await users.create(org, { email: `${uniq()}@example.com`, fullName: 'Live' });
    const first = await users.create(org, { email: `${uniq()}@example.com`, fullName: 'First' });
    const second = await users.create(org, { email: `${uniq()}@example.com`, fullName: 'Second' });
    const svc = await users.create(org, { email: `svc-${uniq()}-${org}@service.pipeshub.internal`, kind: 'service', fullName: 'Bot' });
    const elsewhere = await users.create(other, { email: `${uniq()}@example.com`, fullName: 'Other org' });
    for (const [o, u] of [[org, first], [org, second], [org, svc], [other, elsewhere]] as const) {
      expect(await users.markDeleted(o, u._id), `markDeleted ${u.fullName}`).to.not.equal(null);
      await new Promise((r) => setTimeout(r, 5));
    }
    expect((await users.listPurgeDue(org, later(), 10)).map((u) => u._id)).to.deep.equal([first._id, second._id, svc._id]);
    expect((await users.listPurgeDue(org, later(), 1)).map((u) => u._id)).to.deep.equal([first._id]);
    expect(await users.listPurgeDue(org, new Date(Date.now() - 60_000), 10)).to.deep.equal([]);
  });

  contract(s, 'markDeleted keeps the projects handed to the heir until the restore of the account is finished', async () => {
    const org = await s.newOrg();
    const heir = await users.create(org, { email: `${uniq()}@example.com`, fullName: 'Heir' });
    const u = await users.create(org, { email: `${uniq()}@example.com`, fullName: 'Gone' });
    const projects = [s.newId(), s.newId()];
    const heirProjectRoles = [{ projectId: projects[0]!, role: 'viewer' as const }];
    await users.markDeleted(org, u._id, { onlyLive: true, heirUserId: heir._id, handedOverProjects: projects, heirProjectRoles });
    const [removed] = (await users.listByEmails(org, [u.email])).filter((x) => x.isDeleted);
    expect(removed?.purge).to.deep.equal({ heirUserId: heir._id, handedOverProjects: projects, heirProjectRoles });
    await users.noteClosed(org, await users.prepareReturn(org, [u._id]));
    await users.restoreByEmails(org, [u.email]);
    const open = (await users.getAny(org, u._id))?.purge;
    expect(open).to.deep.include({ heirUserId: heir._id, handedOverProjects: projects, heirProjectRoles });
    await users.setOpenRestore(org, u._id, open!.restoredAt!, null);
    expect((await users.getAny(org, u._id))?.purge).to.equal(undefined);
  });

  contract(s, 'groups.listPurgeDue lists deleted custom groups of the org due by the cutoff, never a live one', async () => {
    const [org, other] = [await s.newOrg(), await s.newOrg()];
    const gone = await groups.create(org, { name: uniq(), type: 'custom' });
    const live = await groups.create(org, { name: uniq(), type: 'custom' });
    const elsewhere = await groups.create(other, { name: uniq(), type: 'custom' });
    await groups.softDelete(org, gone._id);
    await groups.softDelete(other, elsewhere._id);
    const due = (await groups.listPurgeDue(org, later(), 10)).map((g) => g._id);
    expect(due).to.deep.equal([gone._id]);
    expect(await groups.listPurgeDue(org, new Date(Date.now() - 60_000), 10)).to.deep.equal([]);
    expect(await groups.purgeDeleted(org, live._id, later())).to.equal(false);
    expect(await groups.purgeDeleted(org, gone._id, later())).to.equal(true);
    expect(await groups.listPurgeDue(org, later(), 10)).to.deep.equal([]);
  });
});
