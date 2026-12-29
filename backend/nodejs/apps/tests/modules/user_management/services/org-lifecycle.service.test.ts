import { expect } from 'chai';
import sinon from 'sinon';
import { setOAuthTokenRepository } from '../../../../src/libs/repositories/oauth-token';
import { setOAuthAppRepository } from '../../../../src/libs/repositories/oauth-app';
import { setDelegationRepository } from '../../../../src/libs/repositories/delegation';
import { setUserRepository } from '../../../../src/libs/repositories/user';
import { setOrgEraseRepository } from '../../../../src/libs/repositories/org-erase';
import { defaultOrgEraseHooks } from '../../../../src/libs/services/org-erase/hooks';
import { FIRST_PARTY_DEVICE_CLIENT_ID } from '../../../../src/modules/oauth_provider/constants/constants';
import { OrgLifecycleService } from '../../../../src/modules/user_management/services/org-lifecycle.service';

describe('OrgLifecycleService.deactivate', () => {
  const orgId = 'o1';
  let tokens: Record<'revokeAllForClient' | 'revokeAllForUser' | 'revokeAgentRegistrationsForUser' | 'deleteUnusedCodesForUser', sinon.SinonStub>;
  let apps: Record<
    'listInOrg' | 'updateOwned' | 'softDeleteActingAsCreator' | 'listIngestClientIds' | 'softDeleteIngestClient',
    sinon.SinonStub
  >;
  let delegation: Record<'revokeAllFor', sinon.SinonStub>;
  let orgErase: Record<'markDeactivated', sinon.SinonStub>;
  let removeSchedules: sinon.SinonStub;
  let onDeactivate: sinon.SinonStub;
  let service: OrgLifecycleService;

  beforeEach(() => {
    tokens = {
      revokeAllForClient: sinon.stub().resolves(),
      revokeAllForUser: sinon.stub().resolves(),
      revokeAgentRegistrationsForUser: sinon.stub().resolves(),
      deleteUnusedCodesForUser: sinon.stub().resolves(),
    };
    apps = {
      listInOrg: sinon.stub().resolves({
        rows: [
          { _id: 'a1', clientId: 'app1', createdBy: 'u1', status: 'active' },
          { _id: 'a2', clientId: 'app2', createdBy: 'u2', status: 'suspended' },
          { clientId: 'dyn', isDynamic: true, status: 'active' },
          { clientId: FIRST_PARTY_DEVICE_CLIENT_ID },
        ],
        total: 4,
      }),
      updateOwned: sinon.stub().resolves({}),
      softDeleteActingAsCreator: sinon.stub().resolves(),
      listIngestClientIds: sinon.stub().resolves([]),
      softDeleteIngestClient: sinon.stub().resolves(),
    };
    delegation = { revokeAllFor: sinon.stub().resolves(1) };
    orgErase = { markDeactivated: sinon.stub().resolves() };
    setOAuthTokenRepository(tokens as never);
    setOAuthAppRepository(apps as never);
    setDelegationRepository(delegation as never);
    setUserRepository({
      listIdsInOrg: sinon.stub().resolves(['u1', 'u2']),
      listServiceAccounts: sinon.stub().resolves([{ _id: 'sa1' }]),
    } as never);
    setOrgEraseRepository(orgErase as never);
    removeSchedules = sinon.stub().resolves();
    onDeactivate = sinon.stub().resolves();
    service = new OrgLifecycleService({
      removeSchedules,
      hooks: () => ({ ...defaultOrgEraseHooks(async () => 0), onDeactivate }),
      logger: { info: sinon.stub(), error: sinon.stub() } as never,
    });
  });

  afterEach(() => {
    setOAuthTokenRepository();
    setOAuthAppRepository();
    setDelegationRepository();
    setUserRepository();
    setOrgEraseRepository();
  });

  it('removes all schedules, revokes every app\'s and user\'s tokens and marks deactivatedAt', async () => {
    expect(await service.deactivate(orgId)).to.deep.equal({ apps: 2, users: 2 });
    expect(removeSchedules.calledOnceWithExactly(orgId)).to.equal(true);
    expect(tokens.revokeAllForClient.args).to.deep.equal([['app1'], ['app2']]);
    // Only the active app is suspended, and before its tokens are revoked.
    expect(apps.updateOwned.args).to.deep.equal([
      [orgId, 'u1', 'a1', { status: 'suspended' }, { ignoreStale: true }],
    ]);
    expect(apps.updateOwned.calledBefore(tokens.revokeAllForClient)).to.equal(true);
    for (const stub of [tokens.revokeAllForUser, tokens.revokeAgentRegistrationsForUser, tokens.deleteUnusedCodesForUser])
      expect(stub.args).to.deep.equal([['u1'], ['u2']]);
    expect(apps.softDeleteActingAsCreator.args).to.deep.equal([
      [orgId, 'u1', null],
      [orgId, 'u2', null],
    ]);
    expect(delegation.revokeAllFor.args).to.deep.equal([[orgId, 'sa1']]);
    expect(onDeactivate.calledOnceWithExactly(orgId)).to.equal(true);
    const [id, at] = orgErase.markDeactivated.firstCall.args;
    expect(id).to.equal(orgId);
    expect(at).to.be.instanceOf(Date);
  });

  it('deletes the push clients, which no list of apps shows, and revokes their tokens', async () => {
    apps.listIngestClientIds.resolves(['ingest-1']);
    expect((await service.revokeOrgAccess(orgId)).apps).to.equal(3);
    expect(apps.listIngestClientIds.calledOnceWithExactly(orgId)).to.equal(true);
    expect(apps.softDeleteIngestClient.args).to.deep.equal([[orgId, 'ingest-1', null]]);
    expect(tokens.revokeAllForClient.args.flat()).to.include('ingest-1');
  });

  it('is idempotent', async () => {
    await service.deactivate(orgId);
    await service.deactivate(orgId);
    expect(removeSchedules.callCount).to.equal(2);
    expect(orgErase.markDeactivated.callCount).to.equal(2);
  });

  it('skips dynamic and first-party clients', async () => {
    await service.revokeOrgAccess(orgId);
    expect(tokens.revokeAllForClient.args.flat()).to.not.include.members(['dyn', FIRST_PARTY_DEVICE_CLIENT_ID]);
  });

  it('a failed schedule removal leaves the org undeactivated', async () => {
    removeSchedules.rejects(new Error('queue down'));
    let thrown = false;
    try {
      await service.deactivate(orgId);
    } catch {
      thrown = true;
    }
    expect(thrown).to.equal(true);
    expect(orgErase.markDeactivated.called).to.equal(false);
  });

  it('a failing user step still revokes the other users, apps and delegations, and leaves the org undeactivated', async () => {
    apps.softDeleteActingAsCreator.onFirstCall().rejects(new Error('input must be a 24 character hex string'));
    let thrown: unknown;
    try {
      await service.deactivate(orgId);
    } catch (error) {
      thrown = error;
    }
    expect((thrown as Error).message).to.include('user u1');
    expect(tokens.revokeAllForUser.args).to.deep.equal([['u1'], ['u2']]);
    expect(apps.softDeleteActingAsCreator.callCount).to.equal(2);
    expect(tokens.revokeAllForClient.args).to.deep.equal([['app1'], ['app2']]);
    expect(delegation.revokeAllFor.args).to.deep.equal([[orgId, 'sa1']]);
    expect(orgErase.markDeactivated.called).to.equal(false);
  });

  it('a failed schedule removal still revokes access', async () => {
    removeSchedules.rejects(new Error('queue down'));
    await service.deactivate(orgId).catch(() => undefined);
    expect(tokens.revokeAllForUser.callCount).to.equal(2);
  });

  it('pages the org\'s apps', async () => {
    const page = Array.from({ length: 200 }, (_, i) => ({ clientId: `a${i}` }));
    apps.listInOrg.onFirstCall().resolves({ rows: page, total: 201 });
    apps.listInOrg.onSecondCall().resolves({ rows: [{ clientId: 'last' }], total: 201 });
    expect((await service.revokeOrgAccess(orgId)).apps).to.equal(201);
    expect(apps.listInOrg.secondCall.args[1]).to.deep.equal({ skip: 200, limit: 200 });
  });
});
