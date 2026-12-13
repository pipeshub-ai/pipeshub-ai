/** OAuth clean-up: which apps the retention purge may remove, and whether a client still holds a grant. */
import { createHash } from 'crypto';
import { expect } from 'chai';
import { OAuthGrantType } from '../../../../src/libs/repositories/oauth-app';
import { oauthAppsTask } from '../../../../src/libs/services/janitor/oauth-apps.task';
import { FIRST_PARTY_DEVICE_CLIENT_ID, PAT_APP_CLIENT_ID_PREFIX, SERVICE_TOKEN_APP_CLIENT_ID_PREFIX } from '../../../../src/modules/oauth_provider/constants/constants';
import { contract, describeStores, runTask, uniq } from './stores';

const sha = (v: string) => createHash('sha256').update(v).digest('hex');

describeStores('oauth clean-up', (s) => {
  const { apps, tokens } = s.repos;
  const app = (orgId: string, over: { clientId?: string; isDynamic?: boolean } = {}) =>
    apps.create({
      clientId: over.clientId ?? `cid-${uniq()}`,
      clientSecretEncrypted: 'enc',
      name: 'App',
      orgId,
      createdBy: s.newId(),
      redirectUris: ['https://a.example/cb'],
      allowedGrantTypes: [OAuthGrantType.AUTHORIZATION_CODE],
      allowedScopes: ['org:read'],
      isConfidential: false,
      isDynamic: over.isDynamic ?? false,
    });
  /** The organisation's apps left, as ids. */
  const left = async (org: string): Promise<string[]> => s.raw.ids('app', org);
  /** The janitor's oauthApps task to the end (the cutoff `cut`, for deleted apps and dynamic clients alike), every organisation. */
  const purge = (cut: Date, dryRun = false) => {
    const window = Date.now() - cut.getTime();
    return runTask(s, oauthAppsTask, { dryRun, windows: { softDeleteGraceDays: window, expiredAuthArtifactsDays: window } });
  };

  contract(s, 'the oauthApps task: deleted apps changed before the cutoff and old live dynamic apps go, never an internal client', async () => {
    const org = await s.newOrg();
    const cut = new Date(Date.now() + 60_000);
    const deleted = await app(org);
    const recentlyDeleted = await app(org);
    const internal = [
      await app(org, { clientId: `${PAT_APP_CLIENT_ID_PREFIX}${uniq()}` }),
      await app(org, { clientId: `${SERVICE_TOKEN_APP_CLIENT_ID_PREFIX}${uniq()}` }),
      await app(org, { clientId: FIRST_PARTY_DEVICE_CLIENT_ID }),
    ];
    for (const a of [deleted, recentlyDeleted, ...internal]) await s.raw.markAppDeleted(org, a._id);
    await s.raw.setTime('app', org, recentlyDeleted._id, 'updatedAt', new Date(cut.getTime() + 3_600_000));
    await app(org, { isDynamic: true }); // a dynamic client, kept while it is not yet old
    const newDynamic = await app(org, { isDynamic: true });
    await s.raw.setTime('app', org, newDynamic._id, 'createdAt', new Date(cut.getTime() + 3_600_000));
    const manual = await app(org); // live, registered by hand
    const all = await left(org);
    await purge(cut, true);
    expect(await left(org), 'dry-run').to.deep.equal(all);
    await purge(cut);
    expect(await left(org)).to.deep.equal(
      [recentlyDeleted, ...internal, newDynamic, manual].map((a) => a._id).sort(),
    );
    expect(await apps.hardDelete(org, deleted._id)).to.equal(false);
  });

  contract(s, 'the oauthApps task removes the apps of a deleted organisation too', async () => {
    const org = await s.newOrg({ deleted: true });
    const a = await app(org);
    await s.raw.markAppDeleted(org, a._id);
    await purge(new Date(Date.now() + 60_000));
    expect(await left(org)).to.deep.equal([]);
  });

  contract(s, 'pageForRetention pages every app of the organisation, deleted ones too, by id', async () => {
    const org = await s.newOrg();
    const made = [await app(org), await app(org), await app(org)];
    await s.raw.markAppDeleted(org, made[1]!._id);
    const first = await apps.pageForRetention(org, { limit: 2 });
    const rest = await apps.pageForRetention(org, { after: first[1]!.id, limit: 2 });
    expect([...first, ...rest].map((a) => a.id)).to.deep.equal(made.map((a) => a._id).sort());
    expect([...first, ...rest].filter((a) => a.isDeleted).map((a) => a.id)).to.deep.equal([made[1]!._id]);
  });

  describe('hasGrantRowsSince', () => {
    const access = (orgId: string, clientId: string, expiresAt: Date) =>
      tokens.issueAccess({ tokenHash: sha(uniq()), clientId, orgId, userId: s.newId(), scopes: ['org:read'], expiresAt });

    contract(s, 'a client holds a grant while a token is unexpired or was issued after `since`', async () => {
      const org = await s.installOrg();
      const { clientId } = await app(org);
      const past = new Date(Date.now() - 60_000);
      const future = new Date(Date.now() + 60_000);
      expect(await tokens.hasGrantRowsSince(clientId, past)).to.equal(false);
      await access(org, clientId, past);
      expect(await tokens.hasGrantRowsSince(clientId, future), 'expired, issued before since').to.equal(false);
      expect(await tokens.hasGrantRowsSince(clientId, past), 'expired, issued after since').to.equal(true);
      await access(org, clientId, future);
      expect(await tokens.hasGrantRowsSince(clientId, future), 'unexpired').to.equal(true);
    });

    contract(
      s,
      'a token of the client written under another organisation counts too',
      async () => {
        const { clientId } = await app(await s.installOrg());
        await access(await s.newOrg(), clientId, new Date(Date.now() + 60_000));
        expect(await tokens.hasGrantRowsSince(clientId, new Date())).to.equal(true);
      },
      { pg: "N3: PostgreSQL checks the client's (the install's) organisation only; one org holds every grant on a single-organisation install" },
    );
  });
});
