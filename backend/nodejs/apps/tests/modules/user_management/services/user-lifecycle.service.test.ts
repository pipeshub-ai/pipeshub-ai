import { expect } from 'chai';
import sinon from 'sinon';
import { setDelegationRepository } from '../../../../src/libs/repositories/delegation';
import { setOAuthAppRepository } from '../../../../src/libs/repositories/oauth-app';
import { setOAuthTokenRepository } from '../../../../src/libs/repositories/oauth-token';
import { setProjectRepository } from '../../../../src/libs/repositories/project';
import { setSessionFamilyRepository } from '../../../../src/libs/repositories/session-family';
import { setUserRepository, type UserDto } from '../../../../src/libs/repositories/user';
import { ProjectService } from '../../../../src/modules/projects/services/project.service';
import { currentOrgContext, getCurrentOrgId } from '../../../../src/libs/context/orgContext';
import {
  deactivateUser,
  giveBackProjects,
  pickHeir,
  settleProjectsForDataDelete,
  userDeletedEvent,
} from '../../../../src/modules/user_management/services/user-lifecycle.service';

const ORG = '65a000000000000000000001';
const U = '65a0000000000000000000a1';
const A1 = '65a0000000000000000000b1';
const A2 = '65a0000000000000000000b2';

// The person's own projects: p-private only they reach, p-team has a member, p-org is org-wide.
const OWNED = [
  { _id: 'p-private', visibility: 'private', members: [] },
  { _id: 'p-team', visibility: 'private', members: [{ principalId: 't1', principalType: 'team', role: 'viewer' }] },
  { _id: 'p-org', visibility: 'org', members: [] },
];

function install(admins: Array<Partial<UserDto> & { _id: string }>) {
  const calls: string[] = [];
  setSessionFamilyRepository({
    revokeForUser: async (_o: string, user: string, reason: string) => {
      calls.push(`sessions:${user}:${reason}`);
      return 1;
    },
  } as never);
  setUserRepository({
    listAdminIds: async () => admins.map((a) => a._id),
    listLiveByIds: async (_o: string, ids: string[]) =>
      admins.filter((a) => ids.includes(a._id)) as UserDto[],
  } as never);
  setOAuthTokenRepository({
    revokeAllForUser: async (_u: string, reason?: string) => void calls.push(reason === 'owner_removed' ? 'tokens' : 'tokens, no reason'),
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
    transferOwner: async (_o: string, from: string, to: string, onlyIds?: string[]) => {
      calls.push(onlyIds ? `projects ${from}->${to}:${onlyIds.join(',')}` : `projects->${to}`);
      return onlyIds ?? ['p1'];
    },
    list: async (_o: string, _u: string, q: { scope: string; skip: number }) => ({
      rows: q.scope === 'mine' && q.skip === 0 ? OWNED : [],
      total: OWNED.length,
    }),
    listWithLinkedKb: async (o: string, ids: string[]) => {
      calls.push(`linked ${o}:${ids.join(',')}`);
      return [];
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
    setSessionFamilyRepository();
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
    const { heirUserId, handedOverProjects } = await deactivateUser(ORG, U, { actorUserId: A1, reason: 'delete' });
    expect(heirUserId).to.equal(A1);
    expect(handedOverProjects).to.deep.equal(['p1']);
    expect(calls).to.deep.equal([
      `sessions:${U}:user_removed`,
      'tokens',
      'agentRegistrations',
      'codes',
      `delegation:${U}`,
      'appsActingAsUser',
      `apps->${A1}`,
      `projects->${A1}`,
    ]);
  });

  it('deactivateUser runs as the org it names when the caller has none bound (a claim, a directory-sync timer)', async () => {
    const calls = install([{ _id: A1, createdAt: new Date(1) }]);
    // Like the stores, these token writes take the org from the bound context.
    setOAuthTokenRepository({
      revokeAllForUser: async () => void calls.push(`tokens@${String(currentOrgContext().orgId)}`),
      revokeAgentRegistrationsForUser: async () => void calls.push(`agentRegistrations@${String(currentOrgContext().orgId)}`),
      deleteUnusedCodesForUser: async () => void calls.push(`codes@${String(currentOrgContext().orgId)}`),
    } as never);
    expect(getCurrentOrgId()).to.equal(undefined);
    const { heirUserId } = await deactivateUser(ORG, U, { actorUserId: null, reason: 'delete' });
    expect(heirUserId).to.equal(A1);
    expect(calls.filter((c) => c.includes('@'))).to.deep.equal([`tokens@${ORG}`, `agentRegistrations@${ORG}`, `codes@${ORG}`]);
    expect(calls.at(-1)).to.equal(`projects->${A1}`);
  });

  it('deactivateUser delete with deleteData hands over only the projects someone else reaches', async () => {
    const calls = install([{ _id: A1, createdAt: new Date(1) }]);
    const { handedOverProjects } = await deactivateUser(ORG, U, { actorUserId: A1, reason: 'delete', deleteData: true });
    expect(handedOverProjects).to.deep.equal(['p-team', 'p-org']);
    expect(calls.at(-1)).to.equal(`projects ${U}->${A1}:p-team,p-org`);
  });

  it('settleProjectsForDataDelete hands the shared projects to the heir and deletes the private ones', async () => {
    const calls = install([{ _id: A1, createdAt: new Date(1) }]);
    const marked = sinon.stub(ProjectService, 'markDeletedFor').resolves(true);
    try {
      expect(await settleProjectsForDataDelete(ORG, U, A1)).to.deep.equal({ transferred: 2, deleted: 1 });
      expect(marked.calledOnceWithExactly(ORG, 'p-private', U)).to.equal(true);
      expect(calls).to.deep.equal([`projects ${U}->${A1}:p-team,p-org`]);
    } finally {
      marked.restore();
    }
  });

  it('settleProjectsForDataDelete starts no further project write once its signal aborts', async () => {
    const before = new AbortController();
    before.abort(new Error('batch took too long'));
    const calls = install([{ _id: A1, createdAt: new Date(1) }]);
    const marked = sinon.stub(ProjectService, 'markDeletedFor').resolves(true);
    try {
      let failed = false;
      await settleProjectsForDataDelete(ORG, U, A1, before.signal).catch(() => {
        failed = true;
      });
      expect(failed).to.equal(true);
      expect(calls).to.deep.equal([]);
      expect(marked.called).to.equal(false);

      // Given up while the shared projects were handed over: the private ones are not deleted.
      const during = new AbortController();
      setProjectRepository({
        transferOwner: async (_o: string, _f: string, _t: string, onlyIds?: string[]) => {
          during.abort(new Error('batch took too long'));
          return onlyIds ?? [];
        },
        list: async (_o: string, _u: string, q: { scope: string; skip: number }) => ({
          rows: q.scope === 'mine' && q.skip === 0 ? OWNED : [],
          total: OWNED.length,
        }),
      } as never);
      failed = false;
      await settleProjectsForDataDelete(ORG, U, A1, during.signal).catch(() => {
        failed = true;
      });
      expect(failed).to.equal(true);
      expect(marked.called).to.equal(false);
    } finally {
      marked.restore();
    }
  });

  it('settleProjectsForDataDelete hands its signal to the transfer of the shared projects', async () => {
    install([{ _id: A1, createdAt: new Date(1) }]);
    const marked = sinon.stub(ProjectService, 'markDeletedFor').resolves(true);
    const handed: Array<AbortSignal | undefined> = [];
    setProjectRepository({
      transferOwner: async (_o: string, _f: string, _t: string, onlyIds?: string[], signal?: AbortSignal) => {
        handed.push(signal);
        return onlyIds ?? [];
      },
      list: async (_o: string, _u: string, q: { scope: string; skip: number }) => ({
        rows: q.scope === 'mine' && q.skip === 0 ? OWNED : [],
        total: OWNED.length,
      }),
    } as never);
    try {
      const batch = new AbortController();
      await settleProjectsForDataDelete(ORG, U, A1, batch.signal);
      expect(handed).to.deep.equal([batch.signal]);
    } finally {
      marked.restore();
    }
  });

  it('giveBackProjects hands the recorded projects back from the heir, and does nothing without a record', async () => {
    const calls = install([]);
    expect(await giveBackProjects(ORG, U, { heirUserId: A1, handedOverProjects: ['p1', 'p2'] })).to.deep.equal([]);
    expect(calls).to.deep.equal([`projects ${A1}->${U}:p1,p2`, `linked ${ORG}:p1,p2`]);
    expect(await giveBackProjects(ORG, U, { heirUserId: A1 })).to.deep.equal([]);
    expect(await giveBackProjects(ORG, U, { handedOverProjects: ['p1'] })).to.deep.equal([]);
    expect(await giveBackProjects(ORG, U, undefined)).to.deep.equal([]);
    expect(calls).to.have.length(2);
  });

  it('giveBackProjects names the collection of each project that came back, with what the heir is there as a member', async () => {
    install([]);
    const member = (principalId: string, role: string, principalType = 'user') => ({ principalId, principalType, role });
    let asked: unknown[] = [];
    setProjectRepository({
      transferOwner: async () => ['p1', 'p2', 'p3', 'p4'],
      upsertMembers: async () => null,
      listWithLinkedKb: async (...args: unknown[]) => {
        asked = args;
        return [
          { _id: 'p1', linkedKnowledgeBaseId: 'kb1', members: [member(A1, 'editor')] },
          { _id: 'p2', linkedKnowledgeBaseId: 'kb2', members: [member(A2, 'editor'), member(A1, 'viewer')] },
          { _id: 'p3', linkedKnowledgeBaseId: 'kb3', members: [member(A2, 'editor'), member(A1, 'editor', 'team')] },
        ];
      },
    } as never);
    const purge = { heirUserId: A1, handedOverProjects: ['p1', 'p2', 'p3', 'p4', 'p-passed-on'] };
    expect(await giveBackProjects(ORG, U, purge)).to.deep.equal([
      { id: 'kb1', heirRole: 'WRITER' },
      { id: 'kb2', heirRole: 'READER' },
      { id: 'kb3', heirRole: null },
    ]);
    expect(asked).to.deep.equal([ORG, ['p1', 'p2', 'p3', 'p4']]);
  });

  it('an heir who was a member of a handed-over project is that member again after the give-back', async () => {
    const calls = install([{ _id: A1, createdAt: new Date(1) }]);
    const member = (principalId: string, role: string, principalType = 'user') => ({ principalId, principalType, role });
    const added: unknown[] = [];
    setProjectRepository({
      list: async () => ({
        rows: [
          { _id: 'p-member', visibility: 'private', members: [member(A2, 'editor'), member(A1, 'viewer')] },
          { _id: 'p-stranger', visibility: 'private', members: [member(A1, 'editor', 'team')] },
          { _id: 'p-moved-by-another', visibility: 'private', members: [member(A1, 'editor')] },
        ],
        total: 3,
      }),
      transferOwner: async (_o: string, _f: string, _t: string, onlyIds?: string[]) => onlyIds ?? ['p-member', 'p-stranger'],
      upsertMembers: async (...args: unknown[]) => void added.push(args),
      listWithLinkedKb: async () => [],
    } as never);
    const removal = await deactivateUser(ORG, U, { actorUserId: A1, reason: 'delete' });
    expect(removal.heirProjectRoles).to.deep.equal([{ projectId: 'p-member', role: 'viewer' }]);
    expect(calls).to.include('tokens');

    await giveBackProjects(ORG, U, { heirUserId: A1, ...removal } as never);
    expect(added).to.deep.equal([['p-member', [member(A1, 'viewer')], U]]);

    // The heir passed the project on, or it was deleted: it does not come back and nobody is added.
    added.length = 0;
    await giveBackProjects(ORG, U, { ...removal, heirUserId: A1, handedOverProjects: ['p-stranger'] });
    expect(added).to.deep.equal([]);
  });

  it('deactivateUser suspend only revokes (delegation grants included)', async () => {
    const calls = install([{ _id: A1, createdAt: new Date(1) }]);
    const { heirUserId } = await deactivateUser(ORG, U, { actorUserId: null, reason: 'suspend' });
    expect(heirUserId).to.equal(null);
    expect(calls).to.deep.equal([`sessions:${U}:user_removed`, 'tokens', 'agentRegistrations', 'codes', `delegation:${U}`]);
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
