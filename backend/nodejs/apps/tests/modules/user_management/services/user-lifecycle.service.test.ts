import { expect } from 'chai';
import { setDelegationRepository } from '../../../../src/libs/repositories/delegation';
import { setOAuthAppRepository } from '../../../../src/libs/repositories/oauth-app';
import { setOAuthTokenRepository } from '../../../../src/libs/repositories/oauth-token';
import { setProjectRepository } from '../../../../src/libs/repositories/project';
import { setUserRepository, type UserDto } from '../../../../src/libs/repositories/user';
import {
  deactivateUser,
  pickHeir,
  userDeletedEvent,
} from '../../../../src/modules/user_management/services/user-lifecycle.service';

const ORG = '65a000000000000000000001';
const U = '65a0000000000000000000a1';
const A1 = '65a0000000000000000000b1';
const A2 = '65a0000000000000000000b2';

function install(admins: Array<Partial<UserDto> & { _id: string }>) {
  const calls: string[] = [];
  setUserRepository({
    listAdminIds: async () => admins.map((a) => a._id),
    listLiveByIds: async (_o: string, ids: string[]) =>
      admins.filter((a) => ids.includes(a._id)) as UserDto[],
  } as never);
  setOAuthTokenRepository({
    revokeAllForUser: async () => void calls.push('tokens'),
    revokeAgentRegistrationsForUser: async () => void calls.push('agentRegistrations'),
    deleteUnusedCodesForUser: async () => void calls.push('codes'),
  } as never);
  setOAuthAppRepository({
    listClientIdsActingAsCreator: async () => [],
    softDeleteActingAsCreator: async () => void calls.push('appsActingAsUser'),
    transferCreatedBy: async (_o: string, _f: string, to: string) => void calls.push(`apps->${to}`),
  } as never);
  setDelegationRepository({
    revokeAllForSubject: async (_o: string, subject: string) => {
      calls.push(`delegation:${subject}`);
      return 1;
    },
  } as never);
  setProjectRepository({
    transferOwner: async (_o: string, _f: string, to: string) => {
      calls.push(`projects->${to}`);
      return ['p1'];
    },
  } as never);
  return calls;
}

describe('user lifecycle service', () => {
  afterEach(() => {
    setUserRepository();
    setOAuthTokenRepository();
    setOAuthAppRepository();
    setDelegationRepository();
    setProjectRepository();
  });

  it('pickHeir prefers a live admin actor', async () => {
    install([
      { _id: A1, createdAt: new Date(1) },
      { _id: A2, createdAt: new Date(2) },
    ]);
    expect(await pickHeir(ORG, U, A2)).to.equal(A2);
  });

  it('pickHeir falls back to the earliest admin, skipping disabled ones', async () => {
    install([
      { _id: A2, createdAt: new Date(2) },
      { _id: A1, createdAt: new Date(1), isDisabled: true },
    ]);
    expect(await pickHeir(ORG, U, null)).to.equal(A2);
    expect(await pickHeir(ORG, U, '65a0000000000000000000ff')).to.equal(A2);
  });

  it('pickHeir returns null when there is no other admin, and never the user', async () => {
    install([{ _id: U, createdAt: new Date(1) }]);
    expect(await pickHeir(ORG, U, U)).to.equal(null);
  });

  it('deactivateUser delete revokes, then hands apps and projects to the heir', async () => {
    const calls = install([{ _id: A1, createdAt: new Date(1) }]);
    const { heirUserId } = await deactivateUser(ORG, U, { actorUserId: A1, reason: 'delete' });
    expect(heirUserId).to.equal(A1);
    expect(calls).to.deep.equal([
      'tokens',
      'agentRegistrations',
      'codes',
      `delegation:${U}`,
      'appsActingAsUser',
      `apps->${A1}`,
      `projects->${A1}`,
    ]);
  });

  it('deactivateUser suspend only revokes (delegation grants included)', async () => {
    const calls = install([{ _id: A1, createdAt: new Date(1) }]);
    const { heirUserId } = await deactivateUser(ORG, U, { actorUserId: null, reason: 'suspend' });
    expect(heirUserId).to.equal(null);
    expect(calls).to.deep.equal(['tokens', 'agentRegistrations', 'codes', `delegation:${U}`]);
  });

  it('deactivateUser delete without an admin transfers nothing', async () => {
    const calls = install([]);
    const { heirUserId } = await deactivateUser(ORG, U, { actorUserId: null, reason: 'delete' });
    expect(heirUserId).to.equal(null);
    expect(calls.some((c) => c.startsWith('apps->') || c.startsWith('projects->'))).to.equal(false);
    expect(calls).to.include('appsActingAsUser');
  });

  it('a failed revocation throws before anything is handed over', async () => {
    const calls = install([{ _id: A1, createdAt: new Date(1) }]);
    setDelegationRepository({
      revokeAllForSubject: async () => {
        throw new Error('store down');
      },
    } as never);
    let failed = false;
    try {
      await deactivateUser(ORG, U, { actorUserId: A1, reason: 'delete' });
    } catch {
      failed = true;
    }
    expect(failed).to.equal(true);
    expect(calls.some((c) => c.startsWith('projects->'))).to.equal(false);
  });

  it('userDeletedEvent carries the reason, heir and time', () => {
    const e = userDeletedEvent({ orgId: ORG, _id: U, email: 'u@x' }, 'delete', {
      heirUserId: A1,
      deletedAt: 5,
    });
    expect(e.eventType).to.equal('userDeleted');
    expect(e.payload).to.deep.equal({
      orgId: ORG,
      userId: U,
      email: 'u@x',
      reason: 'delete',
      heirUserId: A1,
      deletedAt: 5,
    });
  });
});
