/** Project clean-up: a leaver's projects move to a new owner who is never also a member; deleted projects are purged once due. */
import { expect } from 'chai';
import { contract, describeStores } from './stores';

describeStores('project clean-up', (s) => {
  const { projects } = s.repos;
  const base = { tools: [] as string[] };

  contract(s, 'transferOwner moves live projects only, and the new owner is not left a member', async () => {
    const org = s.newId();
    const [from, to, viewer] = [s.newId(), s.newId(), s.newId()];
    const p = await projects.create(org, from, { ...base, name: 'Owned' });
    await projects.upsertMembers(p._id, [
      { principalId: to, principalType: 'user', role: 'editor' },
      { principalId: viewer, principalType: 'user', role: 'viewer' },
    ], from);
    const gone = await projects.create(org, from, { ...base, name: 'Gone' });
    await projects.markDeleted(gone._id, from);
    const elsewhere = await projects.create(s.newId(), from, { ...base, name: 'Other org' });
    const alone = await projects.create(org, from, { ...base, name: 'Nobody else' });
    const dropped: string[][] = [];
    const ids = await projects.transferOwner(org, from, to, undefined, undefined, undefined, (id, role) => dropped.push([id, role]));
    expect(ids).to.have.members([p._id, alone._id]);
    expect(dropped, 'the row of the new owner, and nobody else\'s').to.deep.equal([[p._id, 'editor']]);
    const moved = await projects.getLive(p._id);
    expect(moved).to.include({ userId: to });
    expect(moved!.members.map((m) => m.principalId)).to.deep.equal([viewer]);
    expect((await projects.getDeleted(gone._id))?.userId).to.equal(from);
    expect((await projects.getLive(elsewhere._id))?.userId).to.equal(from);
  });

  contract(s, 'transferOwner with onlyIds moves those of the owner\'s live projects only', async () => {
    const org = s.newId();
    const [from, to] = [s.newId(), s.newId()];
    const back = await projects.create(org, from, { ...base, name: 'Back' });
    const kept = await projects.create(org, from, { ...base, name: 'Kept' });
    const gone = await projects.create(org, from, { ...base, name: 'Gone' });
    await projects.markDeleted(gone._id, from);
    const notHis = await projects.create(org, s.newId(), { ...base, name: 'Not his' });
    expect(await projects.transferOwner(org, from, to, [back._id, gone._id, notHis._id])).to.deep.equal([back._id]);
    expect((await projects.getLive(back._id))?.userId).to.equal(to);
    expect((await projects.getLive(kept._id))?.userId).to.equal(from);
    expect(await projects.transferOwner(org, from, to, [])).to.deep.equal([]);
  });

  contract(
    s,
    'two transfers of the same owner at once: each project is reported moved by one of them',
    async () => {
      const org = s.newId();
      const [from, a, b] = [s.newId(), s.newId(), s.newId()];
      const ids = [];
      for (let i = 0; i < 5; i++) ids.push((await projects.create(org, from, { ...base, name: `P${String(i)}` }))._id);
      const [toA, toB] = await Promise.all([projects.transferOwner(org, from, a), projects.transferOwner(org, from, b)]);
      for (const id of ids) {
        const owner = (await projects.getLive(id))!.userId;
        expect([a, b]).to.include(owner);
        expect(owner === a ? toA : toB, `project ${id} reported by its new owner's transfer`).to.include(id);
      }
      expect(toA.length + toB.length, 'reported moves').to.equal(ids.length);
    }
  );

  contract(s, 'listPurgeable lists deleted projects of the org due before the cutoff; purge removes those only', async () => {
    const [org, owner] = [s.newId(), s.newId()];
    const live = await projects.create(org, owner, { ...base, name: 'Live' });
    const gone = await projects.create(org, owner, { ...base, name: 'Gone' });
    await projects.markDeleted(gone._id, owner);
    const later = new Date(Date.now() + 60_000);
    expect(await projects.listPurgeable(org, later, null, 10)).to.deep.equal([gone._id]);
    expect(await projects.listPurgeable(org, new Date(Date.now() - 60_000), null, 10)).to.deep.equal([]);
    expect(await projects.listPurgeable(s.newId(), later, null, 10)).to.deep.equal([]);
    expect(await projects.purge(org, live._id)).to.equal(false);
    expect(await projects.purge(s.newId(), gone._id)).to.equal(false);
    expect(await projects.purge(org, gone._id)).to.equal(true);
    expect(await projects.getDeleted(gone._id)).to.equal(null);
    expect(await projects.getLive(live._id)).to.not.equal(null);
  });
});
