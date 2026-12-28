/**
 * Who may choose the account an application's tokens act as, over a real application store:
 * its creator, and an administrator of the same organisation. The store's owner filter is what is under test.
 */
import { expect } from 'chai';
import sinon from 'sinon';
import { OAuthGrantType, getOAuthAppRepository, type OAuthAppRepository } from '../../../src/libs/repositories/oauth-app';
import { getUserRepository } from '../../../src/libs/repositories/user';
import { OAuthAppService } from '../../../src/modules/oauth_provider/services/oauth.app.service';
import { createMockLogger } from '../../helpers/mock-logger';

export function describeTokenIdentityOwnership(o: {
  repo: OAuthAppRepository;
  newId: () => string;
  /** Runs `fn` as a request of `org` does. */
  inOrg: <T>(org: string, fn: () => Promise<T>) => Promise<T>;
}): void {
  describe('choosing the account an application acts as', () => {
    let org: string;
    let creator: string;
    let other: string;
    let account: string;
    let revoke: sinon.SinonStub;
    let service: OAuthAppService;

    beforeEach(() => {
      [org, creator, other, account] = [o.newId(), o.newId(), o.newId(), o.newId()];
      sinon
        .stub(getUserRepository(), 'getLiveFields')
        .callsFake(async (orgId, id) => (orgId === org && id === account ? ({ isDisabled: false } as never) : null));
      revoke = sinon.stub().resolves();
      service = new OAuthAppService(
        createMockLogger() as never,
        {} as never,
        {} as never,
        { revokeAllTokensForApp: revoke } as never,
      );
    });
    afterEach(() => sinon.restore());

    const make = (allowedGrantTypes = [OAuthGrantType.CLIENT_CREDENTIALS]) =>
      o.inOrg(org, () =>
        o.repo.create({
          clientId: `ti-${o.newId()}`,
          clientSecretEncrypted: 'e',
          name: `ti ${o.newId()}`,
          orgId: org,
          createdBy: creator,
          redirectUris: [],
          allowedGrantTypes,
          allowedScopes: ['a'],
          isConfidential: true,
        }),
      );
    const stored = async (id: string) => await o.inOrg(org, () => o.repo.findInOrg(org, id));
    const choose = (id: string, orgId: string, userId: string, isAdmin: boolean, to: string | null = account) =>
      o.inOrg(orgId, () => service.setTokenIdentity(id, orgId, userId, to, isAdmin));
    const failure = async (p: Promise<unknown>): Promise<string> => {
      try {
        await p;
      } catch (error) {
        return (error as Error).message;
      }
      return 'nothing was thrown';
    };

    it("lets an administrator choose it for another person's application, which stays theirs", async () => {
      const app = await make();

      await choose(app._id, org, other, true);

      const after = await stored(app._id);
      expect(String(after?.tokenIdentityUserId)).to.equal(account);
      expect(String(after?.createdBy)).to.equal(creator);
      expect(revoke.args).to.deep.equal([[app.clientId]]);
    });

    it('lets the creator choose it, without being an administrator', async () => {
      const app = await make();

      await choose(app._id, org, creator, false);

      expect(String((await stored(app._id))?.tokenIdentityUserId)).to.equal(account);
    });

    it("does not let an administrator put another person's application back on its creator", async () => {
      const app = await make();
      await choose(app._id, org, creator, false);

      expect(await failure(choose(app._id, org, other, true, null))).to.equal('OAuth app not found');

      expect(String((await stored(app._id))?.tokenIdentityUserId)).to.equal(account);
    });

    it("answers not found to a person who is neither, and changes nothing", async () => {
      const app = await make();

      expect(await failure(choose(app._id, org, other, false))).to.equal('OAuth app not found');

      expect((await stored(app._id))?.tokenIdentityUserId).to.equal(undefined);
      expect(revoke.called).to.equal(false);
    });

    it("answers not found to another organisation's administrator", async () => {
      const app = await make();

      expect(await failure(choose(app._id, o.newId(), other, true))).to.equal('OAuth app not found');

      expect((await stored(app._id))?.tokenIdentityUserId).to.equal(undefined);
      expect(revoke.called).to.equal(false);
    });

    it('takes from an administrator only an account of the organisation', async () => {
      const app = await make();

      expect(await failure(choose(app._id, org, other, true, o.newId()))).to.contain('was not found');

      expect((await stored(app._id))?.tokenIdentityUserId).to.equal(undefined);
    });

    it("puts the previous account back when an administrator's change cannot revoke the tokens", async () => {
      const app = await make();
      await choose(app._id, org, creator, false);
      const first = account;
      account = o.newId();
      revoke.rejects(new Error('token store down'));

      expect(await failure(choose(app._id, org, other, true))).to.equal('token store down');

      expect(String((await stored(app._id))?.tokenIdentityUserId)).to.equal(first);
    });

    it('leaves a later choice alone when an earlier one fails to revoke the tokens', async () => {
      const app = await make();
      await choose(app._id, org, creator, false);
      const later = o.newId();
      // The first administrator's revocation fails only after a second one has chosen another account.
      revoke.onCall(1).callsFake(async () => {
        account = later;
        await choose(app._id, org, creator, false);
        throw new Error('token store down');
      });
      account = o.newId();

      expect(await failure(choose(app._id, org, other, true))).to.equal('token store down');

      expect(revoke.callCount).to.equal(3);
      expect(String((await stored(app._id))?.tokenIdentityUserId)).to.equal(later);
    });

    it('keeps the account when the application was given client_credentials before the revocation failed', async () => {
      const app = await make([OAuthGrantType.AUTHORIZATION_CODE]);
      const grants = [OAuthGrantType.AUTHORIZATION_CODE, OAuthGrantType.CLIENT_CREDENTIALS];
      revoke.callsFake(async () => {
        await o.repo.updateOwned(org, creator, app._id, { allowedGrantTypes: grants });
        throw new Error('token store down');
      });

      expect(await failure(choose(app._id, org, other, true))).to.equal('token store down');

      expect(String((await stored(app._id))?.tokenIdentityUserId)).to.equal(account);
    });

    it('does not give client_credentials to an application that lost its account meanwhile', async () => {
      const app = await make([OAuthGrantType.AUTHORIZATION_CODE]);
      await choose(app._id, org, creator, false);
      const used = getOAuthAppRepository();
      const read = used.findOwned.bind(used);
      sinon.stub(used, 'findOwned').callsFake(async (...args) => {
        const found = await read(...args);
        await o.repo.updateOwned(org, creator, app._id, { tokenIdentityUserId: undefined });
        return found;
      });

      const edit = o.inOrg(org, () =>
        service.updateApp(app._id, org, creator, true, { allowedGrantTypes: [OAuthGrantType.CLIENT_CREDENTIALS] }),
      );

      expect(await failure(edit)).to.contain('changed while you were editing');
      expect((await stored(app._id))?.allowedGrantTypes).to.deep.equal([OAuthGrantType.AUTHORIZATION_CODE]);
    });

    it('puts the previous account back on an application that has a new owner', async () => {
      const app = await make();
      await choose(app._id, org, creator, false);
      const first = account;
      account = o.newId();
      revoke.callsFake(async () => {
        await o.repo.transferCreatedBy(org, creator, other);
        throw new Error('token store down');
      });

      expect(await failure(choose(app._id, org, other, true))).to.equal('token store down');

      const after = await stored(app._id);
      expect([String(after?.createdBy), String(after?.tokenIdentityUserId)]).to.deep.equal([other, first]);
    });

    it('keeps the account when an application with client_credentials and none before has a new owner', async () => {
      const app = await make();
      revoke.callsFake(async () => {
        await o.repo.transferCreatedBy(org, creator, other);
        throw new Error('token store down');
      });

      expect(await failure(choose(app._id, org, creator, false))).to.equal('token store down');

      const after = await stored(app._id);
      expect([String(after?.createdBy), String(after?.tokenIdentityUserId)]).to.deep.equal([other, account]);
    });

    it('takes the account off again when the revocation fails and the application had none', async () => {
      const app = await make([OAuthGrantType.AUTHORIZATION_CODE]);
      revoke.rejects(new Error('token store down'));

      expect(await failure(choose(app._id, org, other, true))).to.equal('token store down');

      expect((await stored(app._id))?.tokenIdentityUserId ?? undefined).to.equal(undefined);
    });
  });
}
