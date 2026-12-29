/** Org erase: once a deleted organisation is erased, the document store holds none of its rows; other organisations keep theirs. */
import { expect } from 'chai';
import { OAuthGrantType } from '../../../../src/libs/repositories/oauth-app';
import { contract, describeStores, uniq, type Kind, type Store } from './stores';

const KINDS: Kind[] = ['activity', 'app', 'project', 'session'];

describeStores('org erase', (s) => {
  const fill = async (st: Store, org: string) => {
    const user = st.newId();
    await st.repos.activity.record({ orgId: org, userId: user, activityType: 'LOGIN', ipAddress: 'ip' });
    await st.repos.apps.create({
      clientId: `cid-${uniq()}`, clientSecretEncrypted: 'enc', name: 'App', orgId: org, createdBy: user, redirectUris: [],
      allowedGrantTypes: [OAuthGrantType.AUTHORIZATION_CODE], allowedScopes: ['org:read'], isConfidential: false,
    });
    await st.repos.projects.create(org, user, { name: 'P', tools: [] });
    await st.repos.conversation.openSession(
      { orgId: org, userId: user, initiator: user, title: 'c', lastActivityAt: Date.now(), status: 'Complete', sessionType: 'chat' },
      { messageType: 'user_query', content: 'q' },
    );
  };
  const left = async (org: string) => Object.fromEntries(await Promise.all(KINDS.map(async (k) => [k, (await s.raw.ids(k, org)).length])));

  contract(
    s,
    "erasing a deleted organisation removes its rows of every kind, and no other organisation's",
    async () => {
      const [gone, kept] = [await s.newOrg({ deleted: true }), await s.newOrg()];
      await fill(s, gone);
      await fill(s, kept);
      const erase = s.repos.orgErase();
      expect(erase, 'the store has an org erase').to.not.equal(null);
      expect(Object.keys(await erase!.countOrgDocs(gone, new Set()))).to.not.be.empty;
      await erase!.deleteOrgDocs(gone, new Set());
      expect(await erase!.countOrgDocs(gone, new Set())).to.deep.equal({});
      expect(await left(gone)).to.deep.equal({ activity: 0, app: 0, project: 0, session: 0 });
      expect(await left(kept)).to.deep.equal({ activity: 1, app: 1, project: 1, session: 1 });
    },
  );

  contract(s, 'erasing an organisation that had a custom source leaves no hold, no used address and no push client, and another organisation keeps all', async () => {
    const [gone, kept] = [await s.newOrg({ deleted: true }), await s.newOrg()];
    const { users, apps } = s.repos;
    // MongoDB holds an address once over all organisations, so only on PostgreSQL do the two share their people.
    const run = uniq();
    for (const org of [gone, kept]) {
      const [removed, before, there] = ['removed', 'before', 'there'].map((who) => `${who}-${s.kind === 'pg' ? run : org}@example.com`);
      await users.create(org, { email: there, fullName: 'There' });
      await users.markDeleted(org, (await users.create(org, { email: removed, fullName: 'Removed' }))._id);
      // removed under a release before the hold: no address was noted, and the erase itself must not note one
      const old = await users.create(org, { email: before, fullName: 'Before' });
      await users.markDeleted(org, old._id, { undoCreate: true });
      await s.raw.forgetHold(org, old._id);
      await apps.create({
        clientId: `push-${uniq()}`, clientSecretEncrypted: 'enc', name: 'Push', orgId: org, createdBy: s.newId(), redirectUris: [],
        allowedGrantTypes: [OAuthGrantType.CLIENT_CREDENTIALS], allowedScopes: ['connector:ingest'], isConfidential: true,
      });
    }
    const erase = s.repos.orgErase();
    if (!erase) throw new Error('the store has no org erase');
    const all = new Set<string>();
    const [mine, theirs] = [await erase.countOrgDocs(gone, all), await erase.countOrgDocs(kept, all)];
    const kinds = Object.keys(mine).join(' ');
    for (const kind of [/used_?address/i, /users/, /oauth\.?apps?/i]) expect(kinds).to.match(kind);
    await erase.deleteOrgDocs(gone, all);
    expect(await erase.countOrgDocs(gone, all), 'after one pass').to.deep.equal({});
    expect(await erase.countOrgDocs(kept, all)).to.deep.equal(theirs);
  });

  contract(s, 'a retained kind the store does not know stops the erase instead of retaining nothing', async () => {
    const gone = await s.newOrg({ deleted: true });
    await fill(s, gone);
    const erase = s.repos.orgErase();
    expect(erase, 'the store has an org erase').to.not.equal(null);
    const failed = await erase!.deleteOrgDocs(gone, new Set(['NoSuchKind'])).catch((e: unknown) => e);
    expect(failed).to.be.instanceOf(Error);
    expect(await left(gone)).to.deep.equal({ activity: 1, app: 1, project: 1, session: 1 });
  });

  contract(s, 'the erase progress: due and undeactivated lists, each track on its own, a failed check asks again, a passed one ends it', async () => {
    const erase = s.repos.orgErase();
    expect(erase, 'the store has an org erase').to.not.equal(null);
    if (!erase) return;
    const [gone, live] = [await s.newOrg({ deleted: true }), await s.newOrg()];
    expect(await erase.listDeleted(), 'also with no deletedAt').to.include(gone).and.not.include(live);
    await erase.stampMissingDeletedAt(new Date(), 10_000);
    const soon = new Date(Date.now() + 60_000);
    const ids = async (rows: Promise<Array<{ id: string }>>) => (await rows).map((o) => o.id);
    expect(await ids(erase.listEraseDue(soon, 10_000))).to.include(gone).and.not.include(live);
    expect(await ids(erase.listEraseDue(new Date(Date.now() - 3_600_000), 10_000))).to.not.include(gone);
    expect(await ids(erase.listUndeactivated(10_000))).to.include(gone).and.not.include(live);
    await erase.markDeactivated(gone, new Date());
    expect(await ids(erase.listUndeactivated(10_000))).to.not.include(gone);

    const [t1, t2] = [new Date(1_800_000_000_000), new Date(1_800_000_060_000)];
    expect(await erase.getProgress(gone, 'deleted')).to.deep.equal({});
    await erase.markRequested(gone, 'deleted', t1, false);
    await erase.markRequested(gone, 'deleted', t2, true);
    expect(await erase.getProgress(gone, 'deleted')).to.deep.equal({ requestedAt: t2, attempts: 1 });
    expect(await erase.getProgress(gone, 'selected'), 'the other track').to.deep.equal({});

    await erase.markChecked(gone, 'deleted', { at: t2, ok: false, residual: { graph: 2 } }, ['contactEmail']);
    expect(await erase.getProgress(gone, 'deleted')).to.deep.equal({ attempts: 1, zeroCheck: { at: t2, ok: false, residual: { graph: 2 } } });
    expect(await ids(erase.listEraseDue(soon, 10_000))).to.include(gone);

    await erase.markChecked(gone, 'deleted', { at: t2, ok: true, residual: {} }, ['contactEmail', 'phoneNumber']);
    expect(await erase.getProgress(gone, 'deleted')).to.deep.include({ erasedAt: t2, zeroCheck: { at: t2, ok: true, residual: {} } });
    expect(await ids(erase.listEraseDue(soon, 10_000))).to.not.include(gone);
    expect(await erase.listDeleted()).to.not.include(gone);
    expect(await ids(erase.listUndeactivated(10_000)), 'the deactivation mark stays').to.not.include(gone);
  });

  contract(
    s,
    'a failed final check is counted and waits until its retry time, on its own track; a passed one ends it',
    async () => {
      const erase = s.repos.orgErase();
      // A store without an org erase fails the cases above.
      if (!erase) return;
      const gone = await s.newOrg({ deleted: true });
      const [t1, t2] = [new Date(1_800_000_000_000), new Date(1_800_000_060_000)];
      const [r1, r2] = [new Date(t1.getTime() + 3_600_000), new Date(t2.getTime() + 7_200_000)];
      await erase.markRequested(gone, 'deleted', t1, true);
      await erase.markChecked(gone, 'deleted', { at: t1, ok: false, residual: { graph: 2 } }, ['contactEmail'], r1);
      expect(await erase.getProgress(gone, 'deleted')).to.deep.equal({
        attempts: 1, residualChecks: 1, retryAt: r1, zeroCheck: { at: t1, ok: false, residual: { graph: 2 } },
      });
      await erase.markRequested(gone, 'deleted', r1, false);
      await erase.markChecked(gone, 'deleted', { at: t2, ok: false, residual: { 'kv:sessionEnded': 1 } }, [], r2);
      expect(await erase.getProgress(gone, 'deleted')).to.deep.equal({
        attempts: 1, residualChecks: 2, retryAt: r2, zeroCheck: { at: t2, ok: false, residual: { 'kv:sessionEnded': 1 } },
      });
      expect(await erase.getProgress(gone, 'selected'), 'the other track').to.deep.equal({});
      await erase.markChecked(gone, 'deleted', { at: t2, ok: true, residual: {} }, []);
      const due = await erase.listEraseDue(new Date(Date.now() + 60_000), 10_000, new Date());
      expect(due.map((o) => o.id), 'a passed check ends it').to.not.include(gone);
    },
  );

  contract(s, 'organisations waiting out a failed final check hold no slot: five of them do not hide a sixth that is due', async () => {
    const erase = s.repos.orgErase();
    // A store without an org erase fails the cases above.
    if (!erase) return;
    // Deleted before every other organisation of the run, oldest first, so they lead the due list.
    const base = Date.now() - 400 * 86_400_000;
    const cooling: string[] = [];
    for (let i = 0; i < 5; i += 1) cooling.push(await s.newOrg({ deleted: true, deletedAt: new Date(base + i * 1000) }));
    const ready = await s.newOrg({ deleted: true, deletedAt: new Date(base + 5_000) });
    const now = new Date();
    const later = new Date(now.getTime() + 3_600_000);
    for (const org of cooling) {
      await erase.markChecked(org, 'deleted', { at: now, ok: false, residual: { graph: 1 } }, [], later);
    }
    const cutoff = new Date(base + 10_000);
    const due = (await erase.listEraseDue(cutoff, 5, now)).map((o) => o.id);
    expect(due).to.include(ready);
    for (const org of cooling) expect(due, 'a cooling organisation').to.not.include(org);
    // Once their retry time has passed, they are due again, oldest first.
    const after = (await erase.listEraseDue(cutoff, 5, new Date(later.getTime() + 1))).map((o) => o.id);
    expect(after).to.deep.equal(cooling);
  });
});
