/**
 * Contract every OAuthAppRepository must meet. Store-neutral: the store under
 * test supplies the repository and a few raw-store helpers.
 */
import { expect } from 'chai';
import { UniqueConstraintError } from '../../../src/libs/repositories/errors';
import {
  APP_OWNER_FORMAT,
  NO_APP_CREATOR,
  OAuthAppStatus,
  OAuthGrantType,
  type NewOAuthApp,
  type OAuthAppRepository,
} from '../../../src/libs/repositories/oauth-app';

export interface OAuthAppFixture {
  repo: OAuthAppRepository;
  newId(): string;
  /** Key names of the stored row (the shape the services used to read). */
  rawKeys(id: string): Promise<string[]>;
  /** Makes a row older, so ordering does not depend on the clock. */
  setCreatedAt(id: string, at: Date): Promise<void>;
  /** Makes a row look stored by an older release (no owner format). */
  clearOwnerFormat(id: string): Promise<void>;
  /** Stores a knowledge limit as given, past the store's own defaults. */
  setRawKnowledgeLimit(id: string, limit: unknown): Promise<void>;
}

export function describeOAuthAppContract(fx: OAuthAppFixture): void {
  const { repo } = fx;
  const HEX = /^[0-9a-f]{24}$/;
  const mk = (
    org: string,
    user: string,
    over: Partial<NewOAuthApp> = {},
  ): NewOAuthApp => ({
    clientId: `cid-${fx.newId()}`,
    clientSecretEncrypted: 'enc',
    name: 'App',
    orgId: org,
    createdBy: user,
    redirectUris: ['https://a.example/cb'],
    allowedGrantTypes: [OAuthGrantType.AUTHORIZATION_CODE],
    allowedScopes: ['org:read'],
    isConfidential: true,
    ...over,
  });

  it('create returns a DTO with string ids, defaults, a slug, and the same keys as the stored row', async () => {
    const org = fx.newId();
    const user = fx.newId();
    const dto = await repo.create(mk(org, user, { description: 'd' }));
    expect(dto._id).to.match(HEX);
    expect(dto.orgId).to.equal(org);
    expect(dto.createdBy).to.equal(user);
    expect(dto.status).to.equal(OAuthAppStatus.ACTIVE);
    // Every app this code stores says so; the repair looks only at apps without it.
    expect(dto.ownerFormat).to.equal(APP_OWNER_FORMAT);
    expect(dto).to.include({
      isDeleted: false,
      accessTokenLifetime: 3600,
      refreshTokenLifetime: 2592000,
      isConfidential: true,
    });
    expect(dto.slug).to.be.a('string').and.not.equal('');
    expect(dto.createdAt).to.be.instanceOf(Date);
    expect(dto.__v).to.equal(0);
    expect(Object.keys(dto).sort()).to.deep.equal((await fx.rawKeys(dto._id)).sort());
    expect(JSON.parse(JSON.stringify(dto)).orgId).to.equal(org);
  });

  it('create rejects a second app with the same client id', async () => {
    const org = fx.newId();
    const input = mk(org, fx.newId());
    await repo.create(input);
    let caught: unknown;
    try {
      await repo.create({ ...input, name: 'Other' });
    } catch (e) {
      caught = e;
    }
    expect(caught).to.be.instanceOf(UniqueConstraintError);
  });

  it('racing creates of one client id leave exactly one app', async () => {
    const input = mk(fx.newId(), fx.newId());
    const results = await Promise.allSettled(
      Array.from({ length: 6 }, () => repo.create({ ...input })),
    );
    expect(results.filter((r) => r.status === 'fulfilled')).to.have.length(1);
    for (const r of results) {
      if (r.status === 'rejected') expect(r.reason).to.be.instanceOf(UniqueConstraintError);
    }
    expect((await repo.findByClientId(input.clientId))?.clientId).to.equal(input.clientId);
  });

  describe('owned apps', () => {
    it('findOwned returns the creator\'s app in the org only', async () => {
      const org = fx.newId();
      const me = fx.newId();
      const app = await repo.create(mk(org, me));
      expect((await repo.findOwned(org, me, app._id))?._id).to.equal(app._id);
      expect(await repo.findOwned(org, fx.newId(), app._id)).to.equal(null);
      expect(await repo.findOwned(fx.newId(), me, app._id)).to.equal(null);
      expect(await repo.findOwned(org, me, fx.newId())).to.equal(null);
    });

    it('internal and dynamic clients and deleted apps are not owned apps', async () => {
      const org = fx.newId();
      const me = fx.newId();
      const internal = [
        await repo.create(mk(org, me, { clientId: `pat-system:${org}` })),
        await repo.create(mk(org, me, { clientId: `svc-system:${org}` })),
        await repo.create(mk(org, me, { clientId: 'pipeshub-agent' })),
        await repo.create(mk(org, me, { clientId: `ingest-${fx.newId()}` })),
        await repo.create(mk(org, me, { isDynamic: true })),
      ];
      const gone = await repo.create(mk(org, me));
      await repo.updateOwned(org, me, gone._id, { isDeleted: true, deletedBy: me, status: OAuthAppStatus.REVOKED });
      for (const a of [...internal, gone]) {
        expect(await repo.findOwned(org, me, a._id), a.clientId).to.equal(null);
      }
      expect((await repo.listOwned(org, me, { skip: 0, limit: 10 })).total).to.equal(0);
    });

    it('stores an app no person created and finds it by client id, in nobody\'s list', async () => {
      const org = fx.newId();
      const app = await repo.create(mk(org, NO_APP_CREATOR, { isDynamic: true }));
      expect(app.createdBy).to.equal(NO_APP_CREATOR);
      expect((await repo.findLiveByClientId(app.clientId))?.createdBy).to.equal(NO_APP_CREATOR);
      expect(await repo.findInOrg(org, app._id)).to.equal(null);
      expect((await repo.listInOrg(org, { skip: 0, limit: 10 })).total).to.equal(0);
    });

    it('disownInstanceApps: only instance apps an older release stored lose their creator, once', async () => {
      const org = fx.newId();
      const other = fx.newId();
      const borrowed = fx.newId();
      // The first-party device app's client id is one per store on MongoDB: each store's own suite covers it.
      const legacy = await repo.create(mk(org, borrowed, { isDynamic: true }));
      const second = await repo.create(mk(org, borrowed, { isDynamic: true, isConfidential: false }));
      const own = await repo.create(mk(org, borrowed));
      const elsewhere = await repo.create(mk(other, borrowed, { isDynamic: true }));
      for (const a of [legacy, second, own, elsewhere]) await fx.clearOwnerFormat(a._id);
      // Stored by this release: a metadata client keeps the person who consented, whenever the repair runs.
      const consented = await repo.create(mk(org, borrowed, { isDynamic: true }));
      expect(consented.ownerFormat).to.equal(APP_OWNER_FORMAT);

      expect(await repo.disownInstanceApps(org, org)).to.equal(2);

      for (const a of [legacy, second]) {
        const stored = await repo.findByClientId(a.clientId);
        expect(stored, a.clientId).to.include({ createdBy: NO_APP_CREATOR, orgId: org, ownerFormat: APP_OWNER_FORMAT });
      }
      expect((await repo.findByClientId(own.clientId))?.createdBy).to.equal(borrowed);
      expect((await repo.findByClientId(elsewhere.clientId))?.createdBy).to.equal(borrowed);
      expect((await repo.findByClientId(consented.clientId))?.createdBy).to.equal(borrowed);
      expect(await repo.disownInstanceApps(org, org)).to.equal(0);
    });

    it('listOwned: newest first, skip and limit, total, status filter, search', async () => {
      const org = fx.newId();
      const me = fx.newId();
      const now = Date.now();
      const names = ['Alpha tool', 'Beta (v2) tool', 'Gamma'];
      const made = [];
      for (const [i, name] of names.entries()) {
        const a = await repo.create(mk(org, me, { name, description: i === 2 ? 'find me' : undefined }));
        await fx.setCreatedAt(a._id, new Date(now - (names.length - i) * 1000));
        made.push(a);
      }
      await repo.create(mk(org, fx.newId(), { name: 'Not mine' }));
      await repo.updateOwned(org, me, made[1]!._id, { status: OAuthAppStatus.SUSPENDED });

      const all = await repo.listOwned(org, me, { skip: 0, limit: 10 });
      expect(all.total).to.equal(3);
      expect(all.rows.map((r) => r.name)).to.deep.equal(['Gamma', 'Beta (v2) tool', 'Alpha tool']);
      const page = await repo.listOwned(org, me, { skip: 1, limit: 1 });
      expect(page.total).to.equal(3);
      expect(page.rows.map((r) => r.name)).to.deep.equal(['Beta (v2) tool']);
      expect((await repo.listOwned(org, me, { skip: 0, limit: 10, status: 'suspended' })).rows.map((r) => r.name)).to.deep.equal(['Beta (v2) tool']);
      expect((await repo.listOwned(org, me, { skip: 0, limit: 10, search: 'ALPHA' })).total).to.equal(1);
      expect((await repo.listOwned(org, me, { skip: 0, limit: 10, search: 'find' })).rows.map((r) => r.name)).to.deep.equal(['Gamma']);
      // regex metacharacters are literals, never a pattern
      expect((await repo.listOwned(org, me, { skip: 0, limit: 10, search: '(v2)' })).total).to.equal(1);
      expect((await repo.listOwned(org, me, { skip: 0, limit: 10, search: '.*' })).total).to.equal(0);
    });

    it('updateOwned applies the patch, bumps __v when an array is replaced, and returns the new row', async () => {
      const org = fx.newId();
      const me = fx.newId();
      const app = await repo.create(mk(org, me));
      const renamed = await repo.updateOwned(org, me, app._id, { name: 'Renamed', accessTokenLifetime: 60 });
      expect(renamed).to.include({ name: 'Renamed', accessTokenLifetime: 60 });
      expect(renamed?.__v).to.equal(app.__v);
      const scoped = await repo.updateOwned(org, me, app._id, {
        allowedScopes: ['org:read', 'kb:read'],
        redirectUris: ['https://b.example/cb'],
      });
      expect(scoped?.allowedScopes).to.deep.equal(['org:read', 'kb:read']);
      expect(scoped?.redirectUris).to.deep.equal(['https://b.example/cb']);
      expect(scoped!.__v).to.be.greaterThan(app.__v);
      expect((await repo.findOwned(org, me, app._id))?.name).to.equal('Renamed');
    });

    it('updateOwned over a knowledge limit that changed refuses with a conflict, or skips the save with ignoreStale', async () => {
      const org = fx.newId();
      const me = fx.newId();
      const app = await repo.create(mk(org, me));
      const limit = { apps: ['a1'], recordGroups: [], records: [] };
      await repo.updateOwned(org, me, app._id, { name: 'First', knowledgeLimit: limit });
      const stale = { overKnowledgeLimit: { apps: ['other'], recordGroups: [], records: [] } };
      let failure: Error | undefined;
      try {
        await repo.updateOwned(org, me, app._id, { name: 'Lost' }, stale);
      } catch (e) {
        failure = e as Error;
      }
      expect(failure?.message).to.match(/changed while you were editing/);
      await repo.updateOwned(org, me, app._id, { name: 'Skipped' }, { ...stale, ignoreStale: true });
      expect((await repo.findOwned(org, me, app._id))?.name).to.equal('First');
      await repo.updateOwned(org, me, app._id, { name: 'Saved' }, { overKnowledgeLimit: limit });
      expect((await repo.findOwned(org, me, app._id))?.name).to.equal('Saved');
    });

    // A row written before every write filled in all three lists.
    it('updateOwned over a knowledge limit stored with a list missing saves over the limit as read', async () => {
      const org = fx.newId();
      const me = fx.newId();
      const app = await repo.create(mk(org, me));
      await fx.setRawKnowledgeLimit(app._id, { apps: ['a1'] });
      const read = await repo.findOwned(org, me, app._id);
      const removed = await repo.updateOwned(
        org,
        me,
        app._id,
        { knowledgeLimit: undefined },
        { overKnowledgeLimit: read?.knowledgeLimit ?? null },
      );
      expect(removed).to.not.have.property('knowledgeLimit');
    });

    // A limit nothing validated, with a list stored as null.
    it('updateOwned over a knowledge limit stored with a null list saves over the limit as read', async () => {
      const org = fx.newId();
      const me = fx.newId();
      const app = await repo.create(mk(org, me));
      await fx.setRawKnowledgeLimit(app._id, { apps: ['a1'], recordGroups: null });
      const read = await repo.findOwned(org, me, app._id);
      const removed = await repo.updateOwned(
        org,
        me,
        app._id,
        { knowledgeLimit: undefined },
        { overKnowledgeLimit: read?.knowledgeLimit ?? null },
      );
      expect(removed).to.not.have.property('knowledgeLimit');
    });

    it('updateOwned over scopes that changed refuses with a conflict, or skips the save with ignoreStale', async () => {
      const org = fx.newId();
      const me = fx.newId();
      const app = await repo.create(mk(org, me));
      let failure: Error | undefined;
      try {
        await repo.updateOwned(org, me, app._id, { name: 'Lost' }, { overAllowedScopes: ['kb:read'] });
      } catch (e) {
        failure = e as Error;
      }
      expect(failure?.message).to.match(/changed while you were editing/);
      await repo.updateOwned(org, me, app._id, { name: 'Skipped' }, { overAllowedScopes: ['kb:read'], ignoreStale: true });
      expect((await repo.findOwned(org, me, app._id))?.name).to.equal(app.name);
      await repo.updateOwned(org, me, app._id, { allowedScopes: ['kb:read'] }, { overAllowedScopes: app.allowedScopes });
      expect((await repo.findOwned(org, me, app._id))?.allowedScopes).to.deep.equal(['kb:read']);
    });

    it('updateOwned over a client_credentials grant that changed refuses with a conflict, or skips the save with ignoreStale', async () => {
      const org = fx.newId();
      const me = fx.newId();
      const app = await repo.create(mk(org, me));
      let failure: Error | undefined;
      try {
        await repo.updateOwned(org, me, app._id, { name: 'Lost' }, { overClientCredentials: true });
      } catch (e) {
        failure = e as Error;
      }
      expect(failure?.message).to.match(/changed while you were editing/);
      await repo.updateOwned(org, me, app._id, { name: 'Skipped' }, { overClientCredentials: true, ignoreStale: true });
      expect((await repo.findOwned(org, me, app._id))?.name).to.equal(app.name);
      const granted = await repo.updateOwned(
        org,
        me,
        app._id,
        { allowedGrantTypes: [...app.allowedGrantTypes, OAuthGrantType.CLIENT_CREDENTIALS] },
        { overClientCredentials: false, overKnowledgeLimit: null },
      );
      expect(granted?.allowedGrantTypes).to.include(OAuthGrantType.CLIENT_CREDENTIALS);
      await repo.updateOwned(org, me, app._id, { name: 'Saved' }, { overClientCredentials: true });
      expect((await repo.findOwned(org, me, app._id))?.name).to.equal('Saved');
    });

    it('updateOwned that sets a list over a value that changed refuses with a conflict, or skips the save with ignoreStale', async () => {
      const org = fx.newId();
      const me = fx.newId();
      const app = await repo.create(mk(org, me));
      const patch = { allowedGrantTypes: [...app.allowedGrantTypes, OAuthGrantType.CLIENT_CREDENTIALS] };
      let failure: (Error & { statusCode?: number }) | undefined;
      try {
        await repo.updateOwned(org, me, app._id, patch, { overTokenIdentityUserId: fx.newId() });
      } catch (e) {
        failure = e as Error;
      }
      expect([failure?.statusCode, failure?.message]).to.deep.equal([
        409,
        'This application changed while you were editing it. Reload it and save again.',
      ]);
      await repo.updateOwned(org, me, app._id, patch, { overTokenIdentityUserId: fx.newId(), ignoreStale: true });
      expect((await repo.findOwned(org, me, app._id))?.allowedGrantTypes).to.deep.equal(app.allowedGrantTypes);
    });

    it('updateOwned over grant types that changed refuses with a conflict, or skips the save with ignoreStale', async () => {
      const org = fx.newId();
      const me = fx.newId();
      const app = await repo.create(mk(org, me));
      const other = [...app.allowedGrantTypes, OAuthGrantType.REFRESH_TOKEN];
      let failure: Error | undefined;
      try {
        await repo.updateOwned(org, me, app._id, { name: 'Lost' }, { overAllowedGrantTypes: other });
      } catch (e) {
        failure = e as Error;
      }
      expect(failure?.message).to.match(/changed while you were editing/);
      await repo.updateOwned(
        org,
        me,
        app._id,
        { name: 'Skipped' },
        { overAllowedGrantTypes: other, overClientCredentials: false, ignoreStale: true },
      );
      expect((await repo.findOwned(org, me, app._id))?.name).to.equal(app.name);
      await repo.updateOwned(
        org,
        me,
        app._id,
        { name: 'Saved' },
        { overAllowedGrantTypes: app.allowedGrantTypes, overClientCredentials: false },
      );
      expect((await repo.findOwned(org, me, app._id))?.name).to.equal('Saved');
    });

    it('updateOwned over a service account binding that changed refuses with a conflict, or skips the save with ignoreStale', async () => {
      const org = fx.newId();
      const me = fx.newId();
      const svc = fx.newId();
      const app = await repo.create({ ...mk(org, me), tokenIdentityUserId: svc });
      let failure: Error | undefined;
      try {
        await repo.updateOwned(org, me, app._id, { name: 'Lost' }, { overTokenIdentityUserId: null });
      } catch (e) {
        failure = e as Error;
      }
      expect(failure?.message).to.match(/changed while you were editing/);
      await repo.updateOwned(org, me, app._id, { name: 'Skipped' }, { overTokenIdentityUserId: fx.newId(), ignoreStale: true });
      expect((await repo.findOwned(org, me, app._id))?.name).to.equal(app.name);
      await repo.updateOwned(org, me, app._id, { tokenIdentityUserId: undefined }, { overTokenIdentityUserId: svc });
      await repo.updateOwned(org, me, app._id, { name: 'Saved' }, { overTokenIdentityUserId: null });
      expect((await repo.findOwned(org, me, app._id))?.name).to.equal('Saved');
    });

    it('updateOwned over a client secret that was replaced refuses with a conflict, so a rotation is not undone', async () => {
      const org = fx.newId();
      const me = fx.newId();
      const app = await repo.create(mk(org, me));
      const read = app.clientSecretEncrypted;
      // An offboarding rotation lands between the read and the write.
      await repo.updateOwned(org, me, app._id, { clientSecretEncrypted: 'rotated' });
      let failure: Error | undefined;
      try {
        await repo.updateOwned(org, me, app._id, { clientSecretEncrypted: 'regenerated' }, { overClientSecretEncrypted: read });
      } catch (e) {
        failure = e as Error;
      }
      expect(failure?.message).to.match(/changed while you were editing/);
      expect((await repo.findOwned(org, me, app._id))?.clientSecretEncrypted).to.equal('rotated');
      await repo.updateOwned(org, me, app._id, { clientSecretEncrypted: 'regenerated' }, { overClientSecretEncrypted: 'rotated' });
      expect((await repo.findOwned(org, me, app._id))?.clientSecretEncrypted).to.equal('regenerated');
    });

    it('updateOwned clears a field given undefined, and the key is absent afterwards', async () => {
      const org = fx.newId();
      const me = fx.newId();
      const svc = fx.newId();
      const app = await repo.create(mk(org, me, { homepageUrl: 'https://h.example' }));
      const set = await repo.updateOwned(org, me, app._id, { tokenIdentityUserId: svc });
      expect(set?.tokenIdentityUserId).to.equal(svc);
      const cleared = await repo.updateOwned(org, me, app._id, { tokenIdentityUserId: undefined, homepageUrl: undefined });
      expect(cleared).to.not.have.property('tokenIdentityUserId');
      expect(cleared).to.not.have.property('homepageUrl');
      const keys = await fx.rawKeys(app._id);
      expect(keys).to.not.include('tokenIdentityUserId');
      expect(keys).to.not.include('homepageUrl');
    });

    it('a knowledge limit is stored with the app, replaced by a patch and cleared by undefined', async () => {
    const org = fx.newId();
    const me = fx.newId();
    const limit = { apps: ['a-1'], recordGroups: [], records: ['r-1', 'r-2'] };
    const app = await repo.create(mk(org, me, { knowledgeLimit: limit }));
    expect(app.knowledgeLimit).to.deep.equal(limit);
    expect((await repo.findLiveAllowedScopes(app.clientId))?.knowledgeLimit).to.deep.equal(limit);
    const next = { apps: [], recordGroups: ['g-1'], records: [] };
    expect((await repo.updateOwned(org, me, app._id, { knowledgeLimit: next }))?.knowledgeLimit).to.deep.equal(next);
    const cleared = await repo.updateOwned(org, me, app._id, { knowledgeLimit: undefined });
    expect(cleared).to.not.have.property('knowledgeLimit');
    expect(await repo.findLiveAllowedScopes(app.clientId)).to.not.have.property('knowledgeLimit');
    expect(await repo.create(mk(org, me))).to.not.have.property('knowledgeLimit');
  });

  it('updateOwned on an app the caller does not own changes nothing and returns null', async () => {
      const org = fx.newId();
      const me = fx.newId();
      const app = await repo.create(mk(org, me));
      expect(await repo.updateOwned(org, fx.newId(), app._id, { name: 'Hijack' })).to.equal(null);
      expect(await repo.updateOwned(fx.newId(), me, app._id, { name: 'Hijack' })).to.equal(null);
      expect((await repo.findOwned(org, me, app._id))?.name).to.equal('App');
    });

    it('soft delete keeps the row but hides it from owned reads and from live lookups', async () => {
      const org = fx.newId();
      const me = fx.newId();
      const app = await repo.create(mk(org, me));
      const gone = await repo.updateOwned(org, me, app._id, { isDeleted: true, deletedBy: me, status: OAuthAppStatus.REVOKED });
      expect(gone).to.include({ isDeleted: true, status: OAuthAppStatus.REVOKED, deletedBy: me });
      expect(await repo.findOwned(org, me, app._id)).to.equal(null);
      expect(await repo.findLiveByClientId(app.clientId)).to.equal(null);
      expect((await repo.findByClientId(app.clientId))?._id).to.equal(app._id);
    });
  });

  describe('lookups by client id (the org is not known yet)', () => {
    it('findLiveByClientId finds a live app whatever its status, never a deleted one', async () => {
      const org = fx.newId();
      const me = fx.newId();
      const app = await repo.create(mk(org, me));
      await repo.updateOwned(org, me, app._id, { status: OAuthAppStatus.SUSPENDED });
      const found = await repo.findLiveByClientId(app.clientId);
      expect(found?._id).to.equal(app._id);
      expect(found?.status).to.equal(OAuthAppStatus.SUSPENDED);
      expect(await repo.findLiveByClientId('no-such-client')).to.equal(null);
    });

    it('findLiveAllowedScopes returns only the scopes of a live app', async () => {
      const org = fx.newId();
      const me = fx.newId();
      const app = await repo.create(mk(org, me, { allowedScopes: ['a', 'b'] }));
      expect(await repo.findLiveAllowedScopes(app.clientId)).to.deep.equal({
        allowedScopes: ['a', 'b'],
        clientSecretEncrypted: app.clientSecretEncrypted,
      });
      const account = fx.newId();
      await repo.updateOwned(org, me, app._id, { tokenIdentityUserId: account });
      expect((await repo.findLiveAllowedScopes(app.clientId))?.tokenIdentityUserId).to.equal(account);
      await repo.updateOwned(org, me, app._id, { isDeleted: true });
      expect(await repo.findLiveAllowedScopes(app.clientId)).to.equal(null);
    });

    it('create keeps the service account the app is created for', async () => {
      const org = fx.newId();
      const me = fx.newId();
      const svc = fx.newId();
      const app = await repo.create({ ...mk(org, me), tokenIdentityUserId: svc });
      expect(app.tokenIdentityUserId).to.equal(svc);
      expect(await repo.findLiveIdentity(app.clientId)).to.deep.include({ createdBy: me, tokenIdentityUserId: svc });
    });

    it('findLiveIdentity: the creator, or the account the app is pointed at; none once deleted', async () => {
      const org = fx.newId();
      const me = fx.newId();
      const svc = fx.newId();
      const app = await repo.create(mk(org, me));
      expect(await repo.findLiveIdentity(app.clientId)).to.deep.include({ createdBy: me });
      expect(await repo.findLiveIdentity(app.clientId)).to.not.have.property('tokenIdentityUserId');
      await repo.updateOwned(org, me, app._id, { tokenIdentityUserId: svc });
      expect(await repo.findLiveIdentity(app.clientId)).to.deep.include({ createdBy: me, tokenIdentityUserId: svc });
      await repo.updateOwned(org, me, app._id, { isDeleted: true });
      expect(await repo.findLiveIdentity(app.clientId)).to.equal(null);
      expect(await repo.findLiveIdentity('unknown')).to.equal(null);
    });

    it('a client id is matched as a value, never as an operator', async () => {
      await repo.create(mk(fx.newId(), fx.newId()));
      for (const call of [
        () => repo.findLiveByClientId({ $ne: 'x' } as unknown as string),
        () => repo.findLiveAllowedScopes({ $ne: 'x' } as unknown as string),
        () => repo.findByClientId({ $ne: 'x' } as unknown as string),
      ]) {
        try {
          expect(await call()).to.equal(null);
        } catch (e) {
          expect((e as Error).name).to.not.equal('AssertionError');
        }
      }
    });
  });

  describe('apps tied to a person', () => {
    it('listClientIdsActingAs lists live apps pointed at the account', async () => {
      const org = fx.newId();
      const me = fx.newId();
      const svc = fx.newId();
      const a = await repo.create(mk(org, me));
      const b = await repo.create(mk(org, me));
      await repo.create(mk(org, me));
      await repo.updateOwned(org, me, a._id, { tokenIdentityUserId: svc });
      await repo.updateOwned(org, me, b._id, { tokenIdentityUserId: svc });
      await repo.updateOwned(org, me, b._id, { isDeleted: true });
      expect(await repo.listClientIdsActingAs(svc)).to.deep.equal([a.clientId]);
      expect(await repo.listClientIdsActingAs(fx.newId())).to.deep.equal([]);
    });

    it('a deleted person\'s apps: the ones acting as them are deleted, the rest change hands', async () => {
      const org = fx.newId();
      const me = fx.newId();
      const admin = fx.newId();
      const svc = fx.newId();
      const mine = await repo.create(mk(org, me));
      const pat = await repo.create(mk(org, me, { clientId: `pat-system:${org}` }));
      const actsAsMe = await repo.create(mk(org, me, { allowedGrantTypes: [OAuthGrantType.CLIENT_CREDENTIALS] }));
      const actsAsSvc = await repo.create(
        mk(org, me, { allowedGrantTypes: [OAuthGrantType.CLIENT_CREDENTIALS], tokenIdentityUserId: svc }),
      );
      const other = await repo.create(mk(org, fx.newId(), { allowedGrantTypes: [OAuthGrantType.CLIENT_CREDENTIALS] }));
      const elsewhere = await repo.create(mk(fx.newId(), me, { allowedGrantTypes: [OAuthGrantType.CLIENT_CREDENTIALS] }));

      expect(await repo.listClientIdsActingAsCreator(org, me)).to.deep.equal([actsAsMe.clientId]);
      expect((await repo.listClientCredentialsAppsCreatedBy(org, me)).map((a) => a._id)).to.have.members([actsAsMe._id, actsAsSvc._id]);
      const before = Date.now();
      await repo.softDeleteActingAsCreator(org, me, admin);
      expect(await repo.listClientIdsActingAsCreator(org, me)).to.deep.equal([]);
      expect((await repo.findByClientId(actsAsMe.clientId))?.deletedAt).to.be.a('number').within(before, Date.now());
      const row = (await repo.pageForRetention(org, { limit: 50 })).find((r) => r.id === actsAsMe._id);
      expect(row?.deletedAt).to.be.a('number').within(before, Date.now());
      expect(await repo.findByClientId(actsAsMe.clientId)).to.include({
        isDeleted: true,
        status: OAuthAppStatus.REVOKED,
        deletedBy: admin,
      });

      await repo.transferCreatedBy(org, me, admin);
      for (const a of [mine, pat, actsAsSvc]) {
        expect(await repo.findByClientId(a.clientId), a.clientId).to.include({ createdBy: admin, isDeleted: false });
      }
      // A deleted app stays with whoever it was, and other people's and other orgs' apps are untouched.
      expect((await repo.findByClientId(actsAsMe.clientId))?.createdBy).to.equal(me);
      expect((await repo.findByClientId(other.clientId))?.isDeleted).to.equal(false);
      expect(await repo.findByClientId(elsewhere.clientId)).to.include({ createdBy: me, isDeleted: false });
      expect(await repo.findOwned(org, admin, mine._id)).to.not.equal(null);
    });

    it('findInOrg and listInOrg: every creator in the org, same exclusions, optional creator filter', async () => {
      const org = fx.newId();
      const a = fx.newId();
      const b = fx.newId();
      const appA = await repo.create(mk(org, a, { name: 'A' }));
      const appB = await repo.create(mk(org, b, { name: 'B' }));
      await fx.setCreatedAt(appA._id, new Date(Date.now() - 1000));
      const internal = await repo.create(mk(org, a, { clientId: `pat-system:${org}` }));
      const dynamic = await repo.create(mk(org, a, { isDynamic: true }));
      const elsewhere = await repo.create(mk(fx.newId(), a));

      expect((await repo.findInOrg(org, appB._id))?.clientId).to.equal(appB.clientId);
      for (const x of [internal, dynamic, elsewhere]) {
        expect(await repo.findInOrg(org, x._id), x.clientId).to.equal(null);
      }
      const all = await repo.listInOrg(org, { skip: 0, limit: 10 });
      expect(all.total).to.equal(2);
      expect(all.rows.map((r) => r.name)).to.deep.equal(['B', 'A']);
      const onlyA = await repo.listInOrg(org, { skip: 0, limit: 10, createdBy: a });
      expect(onlyA.rows.map((r) => r.name)).to.deep.equal(['A']);
      expect((await repo.listInOrg(org, { skip: 0, limit: 10, search: 'b' })).total).to.equal(1);
    });
  });

  describe('push clients', () => {
    const push = (org: string, me: string) =>
      mk(org, me, {
        clientId: `ingest-${fx.newId()}`,
        allowedGrantTypes: [OAuthGrantType.CLIENT_CREDENTIALS],
        allowedScopes: ['connector:ingest'],
        redirectUris: [],
        tokenIdentityUserId: fx.newId(),
      });

    it('are in no list of apps, and are found by client id and by their own list', async () => {
      const org = fx.newId();
      const me = fx.newId();
      const app = await repo.create(push(org, me));
      expect(await repo.findInOrg(org, app._id)).to.equal(null);
      expect(await repo.findOwned(org, me, app._id)).to.equal(null);
      expect(
        await repo.updateOwned(org, me, app._id, { name: 'Renamed' }),
      ).to.equal(null);
      for (const page of [
        await repo.listInOrg(org, { skip: 0, limit: 10 }),
        await repo.listOwned(org, me, { skip: 0, limit: 10 }),
      ]) {
        expect(page.total).to.equal(0);
        expect(page.rows).to.deep.equal([]);
      }
      expect((await repo.findByClientId(app.clientId))?.name).to.equal('App');
      expect(await repo.listIngestClientIds(org)).to.deep.equal([app.clientId]);
      expect(await repo.listIngestClientIds(fx.newId())).to.deep.equal([]);
    });

    it('softDeleteIngestClient ends one push client of the org and empties its secret', async () => {
      const org = fx.newId();
      const me = fx.newId();
      const app = await repo.create(push(org, me));
      const other = await repo.create(push(org, me));
      await repo.softDeleteIngestClient(fx.newId(), app.clientId, me);
      expect(await repo.findLiveByClientId(app.clientId)).to.not.equal(null);
      await repo.softDeleteIngestClient(org, app.clientId, me);
      await repo.softDeleteIngestClient(org, app.clientId, null);
      const gone = await repo.findByClientId(app.clientId);
      expect(gone).to.include({
        isDeleted: true,
        status: OAuthAppStatus.REVOKED,
        deletedBy: me,
        clientSecretEncrypted: '',
      });
      expect(await repo.listIngestClientIds(org)).to.deep.equal([
        other.clientId,
      ]);
    });

    it('detachIngestClients makes only the removed push clients of that org and account forget it', async () => {
      const org = fx.newId();
      const elsewhere = fx.newId();
      const me = fx.newId();
      const account = fx.newId();
      const make = async (in_: string, over: Parameters<typeof mk>[2]) =>
        repo.create({ ...push(in_, me), ...over });
      const removed = await make(org, { tokenIdentityUserId: account });
      const live = await make(org, { tokenIdentityUserId: account });
      const anothers = await make(org, {});
      const theirs = await make(elsewhere, { tokenIdentityUserId: account });
      const ordinary = await repo.create(mk(org, me, { tokenIdentityUserId: account }));
      await repo.softDeleteIngestClient(org, removed.clientId, me);
      await repo.softDeleteIngestClient(org, anothers.clientId, me);
      await repo.softDeleteIngestClient(elsewhere, theirs.clientId, me);
      await repo.updateOwned(org, me, ordinary._id, { isDeleted: true });

      await repo.detachIngestClients(org, account);

      const actsAs = async (clientId: string) =>
        (await repo.findByClientId(clientId))?.tokenIdentityUserId ?? null;
      expect(await actsAs(removed.clientId)).to.equal(null);
      expect(await actsAs(live.clientId)).to.equal(account);
      expect(await actsAs(anothers.clientId)).to.equal(anothers.tokenIdentityUserId);
      expect(await actsAs(theirs.clientId)).to.equal(account);
      expect(await actsAs(ordinary.clientId)).to.equal(account);
    });

    it('softDeleteIngestClient touches no other kind of client', async () => {
      const org = fx.newId();
      const me = fx.newId();
      const app = await repo.create(mk(org, me));
      await repo.softDeleteIngestClient(org, app.clientId, me);
      expect(await repo.findLiveByClientId(app.clientId)).to.not.equal(null);
    });
  });

  describe('stored client secrets (the SECRET_KEY rotation, ADR-KEY-01)', () => {
    it('listClientSecrets lists every app of the org, deleted ones too, and no other org\'s', async () => {
      const org = fx.newId();
      const me = fx.newId();
      const live = await repo.create(mk(org, me, { clientSecretEncrypted: 'enc-live' }));
      const gone = await repo.create(mk(org, me, { clientSecretEncrypted: 'enc-gone' }));
      await repo.updateOwned(org, me, gone._id, { isDeleted: true });
      await repo.create(mk(fx.newId(), me, { clientSecretEncrypted: 'enc-elsewhere' }));
      const listed = await repo.listClientSecrets(org);
      expect([...listed].sort((a, b) => a.id.localeCompare(b.id))).to.deep.equal(
        [
          { id: live._id, clientSecretEncrypted: 'enc-live' },
          { id: gone._id, clientSecretEncrypted: 'enc-gone' },
        ].sort((a, b) => a.id.localeCompare(b.id)),
      );
      expect(await repo.listClientSecrets(fx.newId())).to.deep.equal([]);
    });

    it('the delete of an app empties its stored secret on every store (the patch OAuthAppService.deleteApp writes)', async () => {
      const org = fx.newId();
      const me = fx.newId();
      const app = await repo.create(mk(org, me, { clientSecretEncrypted: 'enc-del' }));
      await repo.updateOwned(org, me, app._id, { isDeleted: true, deletedBy: me, deletedAt: 1_700_000_000_123, clientSecretEncrypted: '' });
      expect(await repo.listClientSecrets(org)).to.deep.equal([]);
      expect((await repo.findByClientId(app.clientId))?.deletedAt).to.equal(1_700_000_000_123);
    });

    it('replaceClientSecret swaps only while the stored secret is the expected one, and only in its org', async () => {
      const org = fx.newId();
      const me = fx.newId();
      const app = await repo.create(mk(org, me, { clientSecretEncrypted: 'enc-old' }));
      expect(await repo.replaceClientSecret(fx.newId(), app._id, 'enc-old', 'enc-new')).to.equal(false);
      expect(await repo.replaceClientSecret(org, app._id, 'enc-stale', 'enc-new')).to.equal(false);
      expect(await repo.replaceClientSecret(org, fx.newId(), 'enc-old', 'enc-new')).to.equal(false);
      expect(await repo.replaceClientSecret(org, 'not-an-id', 'enc-old', 'enc-new')).to.equal(false);
      expect((await repo.findByClientId(app.clientId))?.clientSecretEncrypted).to.equal('enc-old');
      expect(await repo.replaceClientSecret(org, app._id, 'enc-old', 'enc-new')).to.equal(true);
      expect(await repo.replaceClientSecret(org, app._id, 'enc-old', 'enc-other')).to.equal(false);
      expect((await repo.findByClientId(app.clientId))?.clientSecretEncrypted).to.equal('enc-new');
    });
  });
}
