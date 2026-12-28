import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { Types } from 'mongoose';
import { OAuthAppService } from '../../../../src/modules/oauth_provider/services/oauth.app.service';
import { OAuthApp, OAuthGrantType } from '../../../../src/modules/oauth_provider/schema/oauth.app.schema';
import { Users } from '../../../../src/modules/user_management/schema/users.schema';
import {
  clientCredentialsKnowledgeLimitDefault,
  setClientCredentialsKnowledgeLimit,
} from '../../../../src/modules/oauth_provider/services/client-credentials-knowledge-limit';

function makeService() {
  const logger = {
    info: sinon.stub(),
    debug: sinon.stub(),
    warn: sinon.stub(),
    error: sinon.stub(),
  };
  const tokens = { revokeAllTokensForApp: sinon.stub().resolves() };
  const service = new OAuthAppService(
    logger as any,
    { encrypt: sinon.stub().returns('enc'), decrypt: sinon.stub() } as any,
    { getAllowedScopeNamesForRole: sinon.stub().returns([]) } as any,
    tokens as any,
  );
  return { service, tokens, logger };
}

function stubUser(doc: Record<string, unknown> | null) {
  return sinon.stub(Users, 'findOne').returns({
    select: sinon.stub().returns({
      lean: sinon.stub().returns({ exec: sinon.stub().resolves(doc) }),
    }),
  } as any);
}

describe('pointing an OAuth app at a service account', () => {
  const appId = new Types.ObjectId().toString();
  const orgId = new Types.ObjectId().toString();
  const userId = new Types.ObjectId().toString();
  const serviceAccountId = new Types.ObjectId().toString();

  let app: any;

  beforeEach(() => {
    app = {
      _id: appId,
      createdBy: new Types.ObjectId(userId),
      tokenIdentityUserId: undefined,
      clientId: 'client123',
      name: 'Nightly sync app',
      redirectUris: [],
      allowedGrantTypes: [],
      allowedScopes: [],
      save: sinon.stub().resolvesThis(),
    };
    sinon.stub(OAuthApp, 'findOne').resolves(app);
  });

  afterEach(() => {
    sinon.restore();
    setClientCredentialsKnowledgeLimit(clientCredentialsKnowledgeLimitDefault);
  });

  it('points the app at a service account', async () => {
    stubUser({ isDisabled: false });
    const { service, logger } = makeService();

    await service.setTokenIdentity(appId, orgId, userId, serviceAccountId);

    expect(app.tokenIdentityUserId.toString()).to.equal(serviceAccountId);
    expect(app.save.calledOnce).to.equal(true);
    expect(logger.info.args).to.deep.equal([
      ['OAuth app token identity changed', {
        app_id: appId, org_id: orgId, user_id: userId, service_account_id: serviceAccountId,
      }],
    ]);
  });

  it('leaves createdBy alone, so the app stays manageable', async () => {
    // Moving createdBy would hide the app from Developer Settings for
    // everyone, because nobody can sign in as a service account.
    stubUser({ isDisabled: false });

    await makeService().service.setTokenIdentity(appId, orgId, userId, serviceAccountId);

    expect(app.createdBy.toString()).to.equal(userId);
  });

  it('puts the app back to acting as its creator when passed null', async () => {
    app.tokenIdentityUserId = new Types.ObjectId(serviceAccountId);

    await makeService().service.setTokenIdentity(appId, orgId, userId, null);

    expect(app.tokenIdentityUserId).to.equal(undefined);
  });

  /**
   * Clearing the binding is the same hole by another door.
   *
   * Creating a client_credentials app requires a service account, and adding
   * the grant to an existing app requires one too. Without this, both are one
   * request away from being undone: the app falls back to `createdBy`, and an
   * app created by an administrator carries administrator rights again.
   */
  it('refuses to clear the binding while the app allows client_credentials', async () => {
    app.allowedGrantTypes = [OAuthGrantType.CLIENT_CREDENTIALS];
    app.tokenIdentityUserId = new Types.ObjectId(serviceAccountId);

    let message = '';
    try {
      await makeService().service.setTokenIdentity(appId, orgId, userId, null);
      expect.fail('Should have thrown');
    } catch (error: any) {
      message = error.message ?? '';
    }

    expect(message).to.contain('service account');
    // Unchanged, so a failed call cannot half-apply.
    expect(String(app.tokenIdentityUserId)).to.equal(serviceAccountId);
    expect(app.save.called).to.equal(false);
  });

  it('still allows switching to a different service account', async () => {
    const other = new Types.ObjectId().toString();
    app.allowedGrantTypes = [OAuthGrantType.CLIENT_CREDENTIALS];
    app.tokenIdentityUserId = new Types.ObjectId(serviceAccountId);
    stubUser({ isDisabled: false });

    await makeService().service.setTokenIdentity(appId, orgId, userId, other);

    expect(String(app.tokenIdentityUserId)).to.equal(other);
  });

  // A kept limit is judged for the account the app moves to, before the move.
  it('asks the client_credentials policy about the kept limit for the new account', async () => {
    const other = new Types.ObjectId().toString();
    const kept = { apps: [new Types.ObjectId().toString()], recordGroups: [], records: [] };
    app.allowedGrantTypes = [OAuthGrantType.CLIENT_CREDENTIALS];
    app.tokenIdentityUserId = new Types.ObjectId(serviceAccountId);
    app.knowledgeLimit = kept;
    stubUser({ isDisabled: false });
    const checkSave = sinon.stub().rejects(new Error('refused'));
    setClientCredentialsKnowledgeLimit({ checkSave, tokenLimit: () => undefined });

    let caught: unknown;
    try {
      await makeService().service.setTokenIdentity(appId, orgId, userId, other);
    } catch (error) {
      caught = error;
    }

    expect((caught as Error).message).to.equal('refused');
    expect(checkSave.firstCall.args).to.deep.equal([
      kept, kept, true, { orgId, identityUserId: other, identityChanged: true },
    ]);
    expect(String(app.tokenIdentityUserId)).to.equal(serviceAccountId);
    expect(app.save.called).to.equal(false);
  });

  it('does not ask the policy for an app without client_credentials', async () => {
    stubUser({ isDisabled: false });
    const checkSave = sinon.stub().resolves();
    setClientCredentialsKnowledgeLimit({ checkSave, tokenLimit: () => undefined });

    await makeService().service.setTokenIdentity(appId, orgId, userId, serviceAccountId);

    expect(checkSave.called).to.equal(false);
  });

  /**
   * The migration screen cannot exist without this: it has to show which
   * applications act as a service account and which still act as their
   * creator, and the only way to tell them apart is this field.
   */
  it('returns the binding, so a listing can tell bound from unbound', async () => {
    app.allowedGrantTypes = [OAuthGrantType.CLIENT_CREDENTIALS];
    stubUser({ isDisabled: false });

    const result = await makeService().service.setTokenIdentity(
      appId,
      orgId,
      userId,
      serviceAccountId,
    );

    expect(result.tokenIdentityUserId).to.equal(serviceAccountId);
  });

  it('refuses a colleague, not just any user id', async () => {
    // kind is part of the query, so a person's id finds nothing here and an
    // app cannot be made to act as them.
    const findOne = stubUser(null);

    try {
      await makeService().service.setTokenIdentity(appId, orgId, userId, serviceAccountId);
      expect.fail('expected a non-service account to be refused');
    } catch (error) {
      // The part that tells someone what to do next, not just that it failed.
      expect((error as Error).message).to.contain(
        'Workspace \u2192 Service accounts',
      );
    }
    expect(findOne.firstCall.args[0]).to.include({ kind: 'service' });
  });

  it('refuses a disabled service account', async () => {
    stubUser({ isDisabled: true });

    try {
      await makeService().service.setTokenIdentity(appId, orgId, userId, serviceAccountId);
      expect.fail('expected a disabled service account to be refused');
    } catch (error) {
      expect((error as Error).message).to.contain('disabled');
    }
  });

  it('revokes the tokens the app had already issued', async () => {
    // Those were minted carrying the previous identity, and that claim is
    // what the Python services read to decide whose documents a request may
    // reach. Left alive, the application would go on acting as the previous
    // identity until they expired — the situation this change exists to end.
    stubUser({ isDisabled: false });
    const { service, tokens } = makeService();

    await service.setTokenIdentity(appId, orgId, userId, serviceAccountId);

    expect(tokens.revokeAllTokensForApp.calledOnce).to.equal(true);
    expect(tokens.revokeAllTokensForApp.firstCall.args[0]).to.equal('client123');
  });

  it('puts the identity back when revocation fails', async () => {
    // Otherwise the new identity is committed while every outstanding token
    // still carries the old claim — the application left half-changed.
    stubUser({ isDisabled: false });
    const logger = {
      info: sinon.stub(), debug: sinon.stub(), warn: sinon.stub(), error: sinon.stub(),
    };
    const service = new OAuthAppService(
      logger as any,
      { encrypt: sinon.stub().returns('enc'), decrypt: sinon.stub() } as any,
      { getAllowedScopeNamesForRole: sinon.stub().returns([]) } as any,
      { revokeAllTokensForApp: sinon.stub().rejects(new Error('broker down')) } as any,
    );

    try {
      await service.setTokenIdentity(appId, orgId, userId, serviceAccountId);
      expect.fail('expected the change to fail');
    } catch (error) {
      expect((error as Error).message).to.contain('broker down');
    }
    expect(app.tokenIdentityUserId).to.equal(undefined);
    // Saved twice: the change, then putting it back.
    expect(app.save.callCount).to.equal(2);
  });

  it('saves only over the account it read, so a rollback cannot undo another choice', async () => {
    stubUser({ isDisabled: false });
    for (const read of [undefined, new Types.ObjectId()]) {
      app.tokenIdentityUserId = read;
      app.$where = undefined;
      app.save = sinon.stub().callsFake(async () => {
        expect(String(app.$where.tokenIdentityUserId)).to.equal(String(read ?? null));
        return app;
      });
      await makeService().service.setTokenIdentity(appId, orgId, userId, serviceAccountId);
      expect(app.save.calledOnce).to.equal(true);
    }
  });

  it('revokes on the way back to the creator too', async () => {
    const { service, tokens } = makeService();
    app.tokenIdentityUserId = new Types.ObjectId(serviceAccountId);

    await service.setTokenIdentity(appId, orgId, userId, null);

    expect(tokens.revokeAllTokensForApp.calledOnce).to.equal(true);
  });
});
