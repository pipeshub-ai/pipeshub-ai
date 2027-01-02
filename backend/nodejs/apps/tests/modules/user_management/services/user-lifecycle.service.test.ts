import { expect } from 'chai';
import sinon from 'sinon';
import { setConversationRepository } from '../../../../src/libs/repositories/conversation';
import { setDashboardRepository } from '../../../../src/libs/repositories/dashboard';
import { setDelegationRepository } from '../../../../src/libs/repositories/delegation';
import { setGroupRepository } from '../../../../src/libs/repositories/group';
import { setOAuthAppRepository } from '../../../../src/libs/repositories/oauth-app';
import { setOAuthTokenRepository } from '../../../../src/libs/repositories/oauth-token';
import { getProjectRepository, setProjectRepository } from '../../../../src/libs/repositories/project';
import { setSessionFamilyRepository } from '../../../../src/libs/repositories/session-family';
import type { Tx } from '../../../../src/libs/repositories/uow';
import { getUserRepository, setUserRepository, type HeirProjectRole, type UserDto, type UserPurgeState } from '../../../../src/libs/repositories/user';
import { noDashboards } from '../../../helpers/no-dashboards';
import { ProjectKnowledgeBaseService } from '../../../../src/modules/projects/services/project-kb.service';
import * as connectorUtils from '../../../../src/modules/tokens_manager/utils/connector.utils';
import { ProjectService } from '../../../../src/modules/projects/services/project.service';
import { currentOrgContext, getCurrentOrgId } from '../../../../src/libs/context/orgContext';
import * as auditService from '../../../../src/libs/services/audit';
import { Logger } from '../../../../src/libs/services/logger.service';
import * as configCipher from '../../../../src/libs/secrets/configCipher';
import * as tokenServiceProvider from '../../../../src/libs/services/oauth-token-service.provider';
import {
  deactivateUser,
  giveBackDashboards,
  giveBackProjects,
  handOverDashboards,
  handOverProjects,
  handOverUserApps,
  rotateCreatorClientSecrets,
  leaveGroups,
  leaveProjects,
  pickHeir,
  settleProjectsForDataDelete,
  transferProjects,
  userDeletedEvent,
  withActiveHeir,
} from '../../../../src/modules/user_management/services/user-lifecycle.service';

const ORG = '65a000000000000000000001';
const U = '65a0000000000000000000a1';
const A1 = '65a0000000000000000000b1';
const A2 = '65a0000000000000000000b2';
const A3 = '65a0000000000000000000b3';

/** The open restore as a store keeps it: `state.open` is the account's `purge`. */
const openRestore = (state: { open: UserPurgeState | null }) => ({
  takeHeirProjectRole: async (_o: string, _u: string, at: number, projectId: string) => {
    const roles = state.open?.restoredAt === at ? (state.open.heirProjectRoles ?? []) : [];
    if (!roles.some((r) => r.projectId === projectId)) return false;
    state.open = { ...state.open, heirProjectRoles: roles.filter((r) => r.projectId !== projectId) };
    return true;
  },
  holdOpenRestore: async (_o: string, _u: string, at: number) => state.open?.restoredAt === at,
  putBackHeirProjectRole: async (_o: string, _u: string, at: number, role: HeirProjectRole) => {
    if (state.open?.restoredAt === at) state.open = { ...state.open, heirProjectRoles: [...(state.open.heirProjectRoles ?? []), role] };
  },
});

/** The project store's side of `markAccess`: no check runs, and every note is stored. */
const NOTED = { accessMark: async () => '', moveAccessMark: async () => true };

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
    setOpenRestore: async () => undefined,
    holdOpenRestore: async () => true,
    listAdminIds: async () => admins.map((a) => a._id),
    listLiveByIds: async (_o: string, ids: string[]) =>
      admins.filter((a) => ids.includes(a._id)) as UserDto[],
    holdLiveAdmin: async (_o: string, id: string) => admins.some((a) => a._id === id),
    withAdminLease: async (_o: string, fn: (lease: object) => unknown) => fn({ confirm: async () => true }),
  } as never);
  setOAuthTokenRepository({
    revokeAllForUser: async (_u: string, reason?: string) => void calls.push(reason === 'owner_removed' ? 'tokens' : 'tokens, no reason'),
    revokeAgentRegistrationsForUser: async () => void calls.push('agentRegistrations'),
    deleteUnusedCodesForUser: async () => void calls.push('codes'),
  } as never);
  setOAuthAppRepository({
    listClientCredentialsAppsCreatedBy: async () => [],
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
  setDashboardRepository(noDashboards({ readersOf: async () => ['r1'], handOver: async (_o, from, to, which) => (calls.push(`dashboards ${from}->${to}:${which === 'all' ? which : `read by ${which.readBy.join()}`}`), 0) }));
  setConversationRepository({
    unlinkTakenFrom: async (_o: string, user: string, projectId: string) => {
      calls.push(`chats taken from ${user} out of ${projectId}`);
      return [];
    },
    closeToProjects: async (_o: string, user: string, ids: string[]) => {
      calls.push(`chats of ${user} closed:${ids.join(',')}`);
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
    setDashboardRepository();
    setOAuthTokenRepository();
    setOAuthAppRepository();
    setDelegationRepository();
    setProjectRepository();
    setConversationRepository();
    setSessionFamilyRepository();
    setGroupRepository();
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

  describe('withActiveHeir: who takes over at a repeated delete', () => {
    const stored = { heirUserId: A1, handedOverProjects: ['p-team', 'gone'], heirProjectRoles: [] };
    const removed = { _id: U, orgId: ORG, email: 'u@x', isDeleted: true, deletedAt: new Date(5), purge: stored } as UserDto;
    // `adminIds` have the role; of them only `live` are still there.
    const admins = (adminIds: string[], live: Array<Partial<UserDto>>) => {
      install([]);
      const setPurgeState = sinon.stub().resolves(true);
      setUserRepository({ listAdminIds: async () => adminIds, listLiveByIds: async () => live, setPurgeState, holdRemoved: async () => stored } as never);
      return setPurgeState;
    };

    it('stays the stored admin while they are an active one', async () => {
      const store = admins([A1, A2], [{ _id: A2, createdAt: new Date(1) }, { _id: A1, createdAt: new Date(2) }]);
      expect(await withActiveHeir(removed, false)).to.equal(removed);
      expect(store.called).to.equal(false);
    });

    for (const [what, ids, live] of [
      ['removed', [A1, A2], [{ _id: A2 }]],
      ['demoted', [A2], [{ _id: A2 }]],
      ['disabled', [A1, A2], [{ _id: A1, isDisabled: true }, { _id: A2 }]],
    ] as Array<[string, string[], Array<Partial<UserDto>>]>) {
      it(`is another active admin once the stored one was ${what}, kept for a restore of the projects still left`, async () => {
        const store = admins(ids, live);
        const purge = { ...stored, heirUserId: A2 };
        expect((await withActiveHeir(removed, false)).purge).to.deep.equal(purge);
        expect(store.args.map((a) => a.slice(0, 4))).to.deep.equal([[ORG, U, removed.deletedAt, purge]]);
        expect(store.firstCall.args[5]).to.deep.equal({ whileRequestedAt: null });
      });
    }

    it('takes over what another delete stored meanwhile: its admin, and the projects it added', async () => {
      const store = admins([A2, A3], [{ _id: A2, createdAt: new Date(1) }, { _id: A3, createdAt: new Date(2) }]);
      const now: UserPurgeState = { heirUserId: A3, handedOverProjects: ['p-team', 'p-org'], heirProjectRoles: [] };
      setUserRepository({ ...getUserRepository(), holdRemoved: async () => now } as never);
      const { purge } = await withActiveHeir(removed, false);
      expect(purge).to.deep.include({ heirUserId: A3, handedOverProjects: ['p-team', 'p-org', 'gone'] });
      expect(store.called, 'nothing is written over it').to.equal(false);
    });

    it('is refused, to be tried again, when it changes under the write', async () => {
      const store = admins([A2], [{ _id: A2 }]);
      const holdRemoved = sinon.stub().resolves(stored);
      holdRemoved.onSecondCall().resolves({ ...stored, handedOverProjects: ['p-team', 'gone', 'p-org'] });
      setUserRepository({ ...getUserRepository(), holdRemoved } as never);
      expect(await withActiveHeir(removed, false).then(() => null, (e: Error) => e.message)).to.equal('Another delete changed what is handed over');
      expect(store.called).to.equal(false);
    });

    it('keeps the stored one for a restore when no project is left to hand over', async () => {
      const store = admins([A2], [{ _id: A2 }]);
      const moved = { ...removed, purge: { ...stored, handedOverProjects: ['gone'] } };
      expect((await withActiveHeir(moved, false)).purge?.heirUserId).to.equal(A2);
      expect(store.called).to.equal(false);
    });

    it('a repeated delete with no project left to move leaves the stored one stored, whom a restore asks for them', async () => {
      const store = admins([A2], [{ _id: A2 }]);
      setUserRepository({ ...getUserRepository(), holdLiveAdmin: async () => true } as never);
      const moved = { ...removed, purge: { ...stored, handedOverProjects: ['gone'] } };
      expect(await handOverProjects(await withActiveHeir(moved, false), false)).to.deep.equal([]);
      expect(store.called).to.equal(false);
    });

    it('is nobody without an active admin', async () => {
      const store = admins([], []);
      expect((await withActiveHeir(removed, false)).purge?.heirUserId).to.equal(undefined);
      expect(store.called).to.equal(false);
    });
  });

  it('handOverProjects keeps the roles of the move itself: a member who left after the plan is not put back by a restore', async () => {
    const purge = {
      heirUserId: A1, handedOverProjects: ['p-moved-before', 'p-member', 'p-left'],
      heirProjectRoles: ['p-moved-before', 'p-member', 'p-left'].map((projectId) => ({ projectId, role: 'viewer' as const })),
    };
    const setPurgeState = sinon.stub().resolves(true);
    setUserRepository({ getAny: async () => ({ purge }), holdLiveAdmin: async () => true, setPurgeState, holdRemoved: async () => purge } as never);
    const txs: unknown[] = [];
    setProjectRepository({
      list: async () => ({ rows: [], total: 0 }),
      listWithLinkedKb: async () => [],
      transferOwner: async (...args: unknown[]) => {
        txs.push(args[5]);
        (args[6] as (projectId: string, role: string) => void)('p-member', 'editor');
        return ['p-member', 'p-left'];
      },
    } as never);
    const removed = { _id: U, orgId: ORG, email: 'u@x', isDeleted: true, deletedAt: new Date(5), purge } as UserDto;
    expect(await handOverProjects(removed, false)).to.deep.equal(['p-member', 'p-left']);
    expect(setPurgeState.lastCall.args[3]).to.deep.equal({
      ...purge, heirProjectRoles: [{ projectId: 'p-moved-before', role: 'viewer' }, { projectId: 'p-member', role: 'editor' }],
    });
    expect(txs[0]).to.be.an('object').and.equal(setPurgeState.lastCall.args[4]);
  });

  it('handOverProjects adds to what is stored now: another delete that moved some meanwhile is not written over', async () => {
    const read = { heirUserId: A1, handedOverProjects: ['p1', 'p2'], heirProjectRoles: [{ projectId: 'p1', role: 'viewer' as const }] };
    // The other one moved p1, where the heir was a member no longer, and added p3.
    let now: UserPurgeState = { heirUserId: A1, handedOverProjects: ['p1', 'p3'], heirProjectRoles: [], deleteData: true };
    setUserRepository({
      getAny: async () => ({ purge: now }),
      holdLiveAdmin: async () => true,
      holdRemoved: async () => now,
      setPurgeState: async (_o: string, _u: string, _at: Date, purge: UserPurgeState) => ((now = purge), true),
    } as never);
    setProjectRepository({ list: async () => ({ rows: [], total: 0 }), listWithLinkedKb: async () => [], transferOwner: async () => ['p2'] } as never);
    const removed = { _id: U, orgId: ORG, email: 'u@x', isDeleted: true, deletedAt: new Date(5), purge: read } as UserDto;
    await handOverProjects(removed, false);
    expect(now).to.deep.equal({ heirUserId: A1, handedOverProjects: ['p1', 'p3', 'p2'], heirProjectRoles: [], deleteData: true });

    // It chose another admin: nothing moves to the one this delete knows.
    now = { ...now, heirUserId: A2 };
    const transferOwner = sinon.stub().resolves(['p2']);
    setProjectRepository({ transferOwner, listWithLinkedKb: async () => [] } as never);
    expect(await handOverProjects(removed, false).then(() => 'moved', () => 'refused')).to.equal('refused');
    expect(transferOwner.called).to.equal(false);
  });

  for (const still of [true, false]) {
    it(`leaveGroups: ${still ? 'an account that is still removed leaves its groups, in the unit of work that holds it' : 'one restored meanwhile keeps the groups it is in now'}`, async () => {
      const deletedAt = new Date(5);
      const holdRemoved = sinon.stub().resolves(still ? {} : null);
      const removeFromAll = sinon.stub().resolves();
      setUserRepository({ holdRemoved } as never);
      setGroupRepository({ removeFromAll } as never);
      const failed = await leaveGroups({ _id: U, orgId: ORG, email: 'u@x', isDeleted: true, deletedAt } as UserDto, false).then(() => false, () => true);
      expect(failed).to.equal(!still);
      expect(holdRemoved.firstCall.args.slice(0, 3)).to.deep.equal([ORG, U, deletedAt]);
      const tx: unknown = holdRemoved.firstCall.args[3];
      expect(tx).to.be.an('object');
      expect(removeFromAll.args).to.deep.equal(still ? [[ORG, U, undefined, tx]] : []);
      if (still) expect(removeFromAll.firstCall.args[3]).to.equal(tx);
    });
  }

  for (const still of [true, false]) {
    it(`leaveProjects: ${still ? 'an account that is still removed leaves its projects, in the unit of work that holds it' : 'one restored meanwhile keeps the projects it is in now'}`, async () => {
      const deletedAt = new Date(5);
      const holdRemoved = sinon.stub().resolves(still ? {} : null);
      const removeUserFromAll = sinon.stub().resolves([]);
      setUserRepository({ holdRemoved } as never);
      setProjectRepository({ removeUserFromAll } as never);
      const failed = await leaveProjects({ _id: U, orgId: ORG, email: 'u@x', isDeleted: true, deletedAt } as UserDto, false).then(() => false, () => true);
      expect(failed).to.equal(!still);
      expect(holdRemoved.firstCall.args.slice(0, 3)).to.deep.equal([ORG, U, deletedAt]);
      expect(removeUserFromAll.callCount).to.equal(still ? 1 : 0);
      if (still) {
        expect(removeUserFromAll.firstCall.args.slice(0, 2)).to.deep.equal([ORG, U]);
        expect(removeUserFromAll.firstCall.args[3]).to.be.an('object').and.equal(holdRemoved.firstCall.args[3]);
      }
    });
  }

  it('withActiveHeir: after a move that stopped half way every project goes on to the next heir, for a restore to find', async () => {
    const ids = ['p1', 'p2', 'p3'];
    const purge: UserPurgeState = { heirUserId: A1, handedOverProjects: ids, heirProjectRoles: [] };
    // The first heir got p1 only.
    const owner: Record<string, string> = { p1: A1, p2: U, p3: U };
    install([{ _id: A2 }]);
    setProjectRepository({
      transferOwner: async (_o: string, from: string, to: string, only: string[]) => {
        const moved = only.filter((id) => owner[id] === from);
        for (const id of moved) owner[id] = to;
        return moved;
      },
      list: async (_o: string, user: string) => ({
        rows: ids.filter((id) => owner[id] === user).map((_id) => ({ _id, visibility: 'private', members: [] })),
        total: 0,
      }),
      listWithLinkedKb: async () => [],
    } as never);
    const setPurgeState = sinon.stub().resolves(true);
    setUserRepository({ ...getUserRepository(), setPurgeState, holdRemoved: async () => purge } as never);

    const next = await withActiveHeir({ _id: U, orgId: ORG, email: 'u@x', isDeleted: true, deletedAt: new Date(5), purge } as UserDto, false);
    await transferProjects(ORG, U, A2, ids);
    expect(owner).to.deep.equal({ p1: A2, p2: A2, p3: A2 });
    expect(setPurgeState.firstCall.args[3]).to.deep.equal(next.purge);

    await giveBackProjects(ORG, U, next.purge);
    expect(owner).to.deep.equal({ p1: U, p2: U, p3: U });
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
      // Before the projects move: only the one nobody else can open.
      `chats of ${U} closed:p-private`,
      `linked ${ORG}:p-private,p-team,p-org`,
      `projects->${A1}`,
      `dashboards ${U}->${A1}:all`,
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
    expect(calls.slice(-2)).to.deep.equal([`projects->${A1}`, `dashboards ${U}->${A1}:all`]);
  });

  it('deactivateUser delete with deleteData hands over only the projects and dashboards someone else reaches', async () => {
    const calls = install([{ _id: A1, createdAt: new Date(1) }]);
    const { handedOverProjects } = await deactivateUser(ORG, U, { actorUserId: A1, reason: 'delete', deleteData: true });
    expect(handedOverProjects).to.deep.equal(['p-team', 'p-org']);
    expect(calls.slice(-2)).to.deep.equal([`projects ${U}->${A1}:p-team,p-org`, `dashboards ${U}->${A1}:read by `]);
  });

  it('settleProjectsForDataDelete hands the shared projects to the heir and deletes the private ones', async () => {
    const calls = install([{ _id: A1, createdAt: new Date(1) }]);
    const marked = sinon.stub(ProjectService, 'markDeletedFor').callsFake(async (_o, projectId) => {
      calls.push(`deleted ${projectId}`);
      return true;
    });
    try {
      expect(await settleProjectsForDataDelete(ORG, U, A1)).to.deep.equal({ transferred: 2, deleted: 1 });
      expect(marked.calledOnceWithExactly(ORG, 'p-private', U)).to.equal(true);
      expect(calls).to.deep.equal([`linked ${ORG}:p-team,p-org`, `projects ${U}->${A1}:p-team,p-org`, `chats taken from ${U} out of p-private`, 'deleted p-private']);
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
        listWithLinkedKb: async () => [],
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
      listWithLinkedKb: async () => [],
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

  describe('a change of owner is noted for the check of the project files before it is stored', () => {
    const purge = { heirUserId: A1, handedOverProjects: ['p1', 'p2', 'p4'] };
    const removed = { _id: U, orgId: ORG, email: 'u@x', isDeleted: true, deletedAt: new Date(5), purge } as UserDto;
    const ways: Array<[string, string, () => Promise<unknown>]> = [
      ['a hand-over', U, () => handOverProjects(removed, false)],
      ['a transfer', U, () => transferProjects(ORG, U, A1, ['p1', 'p2', 'p4'])],
      ['a give-back', A1, () => giveBackProjects(ORG, U, purge)],
    ];
    const setUp = (owner: string, refused = false): string[] => {
      const calls: string[] = [];
      const row = (id: string, userId = '') => ({ _id: id, orgId: ORG, userId, visibility: 'org', members: [], linkedKnowledgeBaseId: `kb-${id}` });
      setUserRepository({ getAny: async () => ({ purge }), holdLiveAdmin: async () => true, setPurgeState: async () => true, holdRemoved: async () => purge } as never);
      setProjectRepository({
        list: async () => ({ rows: [row('p1'), row('p2'), row('p3')], total: 3 }),
        // p2 has no files; p4 went to somebody else meanwhile.
        listWithLinkedKb: async (_o: string, ids: string[]) => [row('p1', owner), row('p3', owner), row('p4', A2)].filter((p) => ids.includes(p._id)),
        accessMark: async () => '',
        moveAccessMark: async (id: string, _from: string, to: string) => {
          if (refused) throw new Error('store down');
          calls.push(`note ${id} ${/^\d+:/.test(to)}`);
          return true;
        },
        transferOwner: async () => { calls.push('move'); return []; },
      } as never);
      return calls;
    };
    for (const [what, owner, run] of ways) {
      it(`${what}: only a project that moves and has files`, async () => {
        const calls = setUp(owner);
        await run();
        expect(calls).to.deep.equal(['note p1 true', 'move']);
      });
      it(`${what}: nothing moves when it cannot be noted`, async () => {
        const calls = setUp(owner, true);
        let failed: unknown;
        await run().catch((error: unknown) => { failed = error; });
        expect(String(failed)).to.include('store down');
        expect(calls).to.not.include('move');
      });
    }

    it('a hand-over notes also what another delete stored and did not move', async () => {
      const calls = setUp(U);
      const stored = { ...purge, handedOverProjects: ['p1', 'p3'] };
      setUserRepository({ ...getUserRepository(), getAny: async () => ({ purge: stored }), holdRemoved: async () => stored } as never);
      await handOverProjects(removed, false);
      expect(calls).to.deep.equal(['note p1 true', 'note p3 true', 'move']);
    });

    it('a hand-over starts again when another delete adds a project after the note, and moves nothing before that one is noted', async () => {
      const calls = setUp(U);
      const more = { ...purge, handedOverProjects: ['p1', 'p3'] };
      const getAny = sinon.stub().resolves({ purge: more });
      getAny.onFirstCall().resolves({ purge });
      setUserRepository({ ...getUserRepository(), getAny, holdRemoved: async () => more } as never);
      await handOverProjects(removed, false);
      expect(calls).to.deep.equal(['note p1 true', 'note p1 true', 'note p3 true', 'move']);
    });
  });

  it('giveBackProjects hands the recorded projects back from the heir, and does nothing without a record', async () => {
    const calls = install([]);
    expect(await giveBackProjects(ORG, U, { heirUserId: A1, handedOverProjects: ['p1', 'p2'] })).to.deep.equal([]);
    expect(calls).to.deep.equal([`linked ${ORG}:p1,p2`, `projects ${A1}->${U}:p1,p2`, `linked ${ORG}:p1,p2`]);
    expect(await giveBackProjects(ORG, U, { heirUserId: A1 })).to.deep.equal([]);
    expect(await giveBackProjects(ORG, U, { handedOverProjects: ['p1'] })).to.deep.equal([]);
    expect(await giveBackProjects(ORG, U, undefined)).to.deep.equal([]);
    expect(calls).to.have.length(3);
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
          { _id: 'p1', userId: U, linkedKnowledgeBaseId: 'kb1', members: [member(A1, 'editor')] },
          { _id: 'p2', userId: U, linkedKnowledgeBaseId: 'kb2', members: [member(A2, 'editor'), member(A1, 'viewer')] },
          { _id: 'p3', userId: U, linkedKnowledgeBaseId: 'kb3', members: [member(A2, 'editor'), member(A1, 'editor', 'team')] },
          { _id: 'p-passed-on', userId: A2, linkedKnowledgeBaseId: 'kb4', members: [member(A1, 'editor')] },
        ];
      },
    } as never);
    const purge = { heirUserId: A1, handedOverProjects: ['p1', 'p2', 'p3', 'p4', 'p-passed-on'] };
    expect(await giveBackProjects(ORG, U, purge)).to.deep.equal([
      { id: 'kb1', heirRole: 'WRITER' },
      { id: 'kb2', heirRole: 'READER' },
      { id: 'kb3', heirRole: null },
    ]);
    expect(asked).to.deep.equal([ORG, purge.handedOverProjects]);
  });

  it('an heir who was a member of a handed-over project is that member again after the give-back', async () => {
    const calls = install([{ _id: A1, createdAt: new Date(1) }]);
    const member = (principalId: string, role: string, principalType = 'user') => ({ principalId, principalType, role });
    const added: unknown[] = [];
    let given = false;
    type Dropped = (projectId: string, role: string) => void;
    setProjectRepository({
      list: async () => ({
        rows: [
          { _id: 'p-member', visibility: 'private', members: [member(A2, 'editor'), ...(given ? [] : [member(A1, 'viewer')])] },
          { _id: 'p-stranger', visibility: 'private', members: [member(A1, 'editor', 'team')] },
          { _id: 'p-moved-by-another', visibility: 'private', members: [member(A1, 'editor')] },
          // Still listed, but A1 left it before the move.
          { _id: 'p-left', visibility: 'private', members: given ? [] : [member(A1, 'editor')] },
        ],
        total: 4,
      }),
      transferOwner: async (_o: string, _f: string, _t: string, onlyIds?: string[], _s?: AbortSignal, _tx?: Tx, onMemberDropped?: Dropped) => {
        onMemberDropped?.('p-member', 'viewer');
        return onlyIds ?? ['p-member', 'p-stranger', 'p-left'];
      },
      upsertMembers: async (...args: unknown[]) => void added.push(args),
      listWithLinkedKb: async () => [],
    } as never);
    const removal = await deactivateUser(ORG, U, { actorUserId: A1, reason: 'delete' });
    expect(removal.heirProjectRoles).to.deep.equal([{ projectId: 'p-member', role: 'viewer' }]);
    expect(calls).to.include('tokens');

    given = true; // the move dropped the heir's own row
    const purge = { ...removal, heirUserId: A1, restoredAt: 7 };
    setUserRepository(openRestore({ open: purge }) as never);
    await giveBackProjects(ORG, U, purge);
    expect(added.map((args) => (args as unknown[]).slice(0, 3))).to.deep.equal([['p-member', [member(A1, 'viewer')], U]]);

    // The heir passed the project on, or it was deleted: it does not come back and nobody is added.
    added.length = 0;
    setUserRepository(openRestore({ open: purge }) as never);
    await giveBackProjects(ORG, U, { ...purge, handedOverProjects: ['p-stranger'] });
    expect(added).to.deep.equal([]);
  });

  describe('a give-back of projects that stopped half-way', () => {
    const member = (principalId: string, role: string) => ({ principalId, principalType: 'user', role });
    const steps = ['transferOwner', 'list', 'takeHeirProjectRole', 'upsertMembers', 'listWithLinkedKb'] as const;

    /** `p1` and `p2` went from U to A1, who was a viewer of `p1` before; `failing` fails once. */
    const world = (failing?: (typeof steps)[number]) => {
      const projects = ['p1', 'p2'].map((id) => ({
        _id: id, userId: A1, visibility: 'private', linkedKnowledgeBaseId: `kb-${id}`, members: [member(A2, 'editor')],
      }));
      const state: { open: UserPurgeState | null } = { open: {
        heirUserId: A1, handedOverProjects: ['p1', 'p2'], heirProjectRoles: [{ projectId: 'p1', role: 'viewer' }], restoredAt: 7,
      } };
      let left = failing;
      const step = <A extends unknown[], R>(name: (typeof steps)[number], run: (...args: A) => R) => async (...args: A) => {
        if (left === name) {
          left = undefined;
          throw new Error(`${name} down`);
        }
        return run(...args);
      };
      setProjectRepository({
        ...NOTED,
        transferOwner: step('transferOwner', (_o: string, from: string, to: string, ids: string[]) => {
          const moved = projects.filter((p) => ids.includes(p._id) && p.userId === from);
          for (const p of moved) Object.assign(p, { userId: to, members: p.members.filter((m) => m.principalId !== to) });
          return moved.map((p) => p._id);
        }),
        list: step('list', (_o: string, who: string, q: { skip: number }) => ({
          rows: q.skip === 0 ? projects.filter((p) => p.userId === who) : [], total: 2,
        })),
        upsertMembers: step('upsertMembers', (id: string, rows: Array<ReturnType<typeof member>>) =>
          void projects.find((p) => p._id === id)!.members.push(...rows)),
        getLive: async (id: string) => projects.find((p) => p._id === id) ?? null,
        listWithLinkedKb: step('listWithLinkedKb', (_o: string, ids: string[]) => projects.filter((p) => ids.includes(p._id))),
      } as never);
      const users = openRestore(state);
      setUserRepository({ ...users, takeHeirProjectRole: step('takeHeirProjectRole', users.takeHeirProjectRole) } as never);
      return { projects, state, run: (purge = state.open) => giveBackProjects(ORG, U, purge ?? undefined) };
    };

    for (const failing of steps) {
      it(`is finished by the next run when ${failing} failed, and ends as an undisturbed one`, async () => {
        const undisturbed = world();
        const expected = await undisturbed.run();
        expect(expected).to.deep.equal([{ id: 'kb-p1', heirRole: 'READER' }, { id: 'kb-p2', heirRole: null }]);

        const { projects, run } = world(failing);
        const failed = await run().then(() => null, (e: Error) => e.message);
        expect(failed).to.equal(`${failing} down`);
        expect(await run()).to.deep.equal(expected);
        expect(projects).to.deep.equal(undisturbed.projects);
        expect(await run(), 'run once more').to.deep.equal(expected);
        expect(projects).to.deep.equal(undisturbed.projects);
      });
    }

    it('puts each membership back once: one the owner took away since stays away when another project failed', async () => {
      const [p1, p2] = ['p1', 'p2'].map((id) => ({ _id: id, userId: U, members: [] as Array<ReturnType<typeof member>> }));
      const projects = [p1!, p2!];
      const state: { open: UserPurgeState } = { open: {
        heirUserId: A1, handedOverProjects: ['p1', 'p2'], restoredAt: 7,
        heirProjectRoles: [{ projectId: 'p1', role: 'viewer' }, { projectId: 'p2', role: 'editor' }],
      } };
      let down = true;
      setProjectRepository({
        transferOwner: async () => [],
        list: async (_o: string, _w: string, q: { skip: number }) => ({ rows: q.skip === 0 ? projects : [], total: 2 }),
        upsertMembers: async (id: string, rows: Array<ReturnType<typeof member>>) => {
          if (id === 'p2' && down) throw new Error('store down');
          projects.find((p) => p._id === id)!.members.push(...rows);
        },
        getLive: async (id: string) => projects.find((p) => p._id === id) ?? null,
        listWithLinkedKb: async () => [],
      } as never);
      setUserRepository(openRestore(state) as never);

      expect(await giveBackProjects(ORG, U, state.open).then(() => null, (e: Error) => e.message)).to.equal('store down');
      expect(p1!.members).to.deep.equal([member(A1, 'viewer')]);
      p1!.members = [];
      down = false;
      await giveBackProjects(ORG, U, state.open);

      expect(p1!.members).to.deep.equal([]);
      expect(p2!.members).to.deep.equal([member(A1, 'editor')]);
      expect(state.open).to.deep.equal({ heirUserId: A1, handedOverProjects: ['p1', 'p2'], heirProjectRoles: [], restoredAt: 7 });
    });

    it('takes a project where the heir already is a member off the list, before another one fails', async () => {
      const [p1, p2] = ['p1', 'p2'].map((id) => ({ _id: id, userId: U, members: [] as Array<ReturnType<typeof member>> }));
      p1!.members = [member(A1, 'viewer')];
      const state: { open: UserPurgeState } = { open: {
        heirUserId: A1, handedOverProjects: ['p1', 'p2'], restoredAt: 7,
        heirProjectRoles: [{ projectId: 'p1', role: 'viewer' }, { projectId: 'p2', role: 'editor' }],
      } };
      let down = true;
      setProjectRepository({
        transferOwner: async () => [],
        list: async (_o: string, _w: string, q: { skip: number }) => ({ rows: q.skip === 0 ? [p1, p2] : [], total: 2 }),
        upsertMembers: async (id: string, rows: Array<ReturnType<typeof member>>) => {
          if (down) throw new Error('store down');
          (id === 'p1' ? p1 : p2)!.members.push(...rows);
        },
        getLive: async (id: string) => (id === 'p1' ? p1 : p2) ?? null,
        listWithLinkedKb: async () => [],
      } as never);
      setUserRepository(openRestore(state) as never);

      expect(await giveBackProjects(ORG, U, state.open).then(() => null, (e: Error) => e.message)).to.equal('store down');
      expect(state.open.heirProjectRoles).to.deep.equal([{ projectId: 'p2', role: 'editor' }]);
      p1!.members = [];
      down = false;
      await giveBackProjects(ORG, U, state.open);

      expect([p1!.members, p2!.members]).to.deep.equal([[], [member(A1, 'editor')]]);
      expect(state.open.heirProjectRoles).to.deep.equal([]);
    });

    it('a run that read the restore before another one finished it does not put back a heir the owner removed since', async () => {
      const { projects, state, run } = world();
      const readBefore = state.open;
      await run();
      projects[0]!.members = [member(A2, 'editor')];
      await run(readBefore);
      expect(projects[0]!.members).to.deep.equal([member(A2, 'editor')]);
    });

    it('a run that comes after another delete handed the projects to the same heir moves nothing', async () => {
      const { projects, state, run } = world();
      const readBefore = state.open;
      await run();
      state.open = null; // finished, and then U was removed again
      for (const p of projects) p.userId = A1;
      expect(await run(readBefore)).to.equal(null);
      expect(projects.map((p) => p.userId)).to.deep.equal([A1, A1]);
    });

    it('holds the open restore in the unit of work that moves the projects', async () => {
      const { run } = world();
      const move = sinon.spy(getProjectRepository(), 'transferOwner');
      const hold = sinon.spy(getUserRepository(), 'holdOpenRestore');
      await run();
      expect(hold.firstCall.args.slice(0, 3)).to.deep.equal([ORG, U, 7]);
      expect(hold.firstCall.args[3]).to.be.an('object').and.equal(move.firstCall.args[5]);
    });

    it('a member who was added although the write reported a failure is not put back once the owner removed them', async () => {
      const { projects, state, run } = world();
      const repo = getProjectRepository();
      const add = repo.upsertMembers.bind(repo);
      repo.upsertMembers = async (...args) => {
        await add(...args);
        throw new Error('answer lost');
      };
      expect(await run().then(() => null, (e: Error) => e.message)).to.equal('answer lost');
      expect(projects[0]!.members).to.deep.include(member(A1, 'viewer'));
      expect(state.open!.heirProjectRoles).to.deep.equal([]);

      repo.upsertMembers = add;
      projects[0]!.members = [member(A2, 'editor')];
      await run();
      expect(projects[0]!.members).to.deep.equal([member(A2, 'editor')]);
    });

    it('says which project the heir may be missing from when that cannot be looked up after a failed write', async () => {
      const { run } = world('upsertMembers');
      getProjectRepository().getLive = async () => {
        throw new Error('store down');
      };
      const error = sinon.stub(Logger.getInstance(), 'error');
      try {
        expect(await run().then(() => null, (e: Error) => e.message)).to.equal('upsertMembers down');
        expect(error.firstCall.args[1]).to.deep.equal({ projectId: 'p1', heirUserId: A1, role: 'viewer', error: 'Error' });
      } finally {
        error.restore();
      }
    });

    it('asks the store to leave a role the heir was given meanwhile, in the unit of work that takes theirs off the list', async () => {
      const { run } = world();
      const add = sinon.stub(getProjectRepository(), 'upsertMembers').resolves(null);
      const take = sinon.spy(getUserRepository(), 'takeHeirProjectRole');
      await run();
      const { tx, ...opts } = add.firstCall.args[3]!;
      expect(opts).to.deep.equal({ onlyNew: true, ownerUserId: U });
      expect(tx).to.be.an('object').and.equal(take.firstCall.args[4]);
      expect(take.firstCall.args.slice(0, 4)).to.deep.equal([ORG, U, 7, 'p1']);
    });

    it('leaves out a heir the owner removed, and keeps the role the owner gave them, in between', async () => {
      const removed = world();
      await removed.run();
      removed.projects[0]!.members = [member(A2, 'editor')];
      expect(await removed.run()).to.deep.equal([{ id: 'kb-p1', heirRole: null }, { id: 'kb-p2', heirRole: null }]);
      expect(removed.projects[0]!.members).to.deep.equal([member(A2, 'editor')]);

      const changed = world('upsertMembers');
      await changed.run().catch(() => undefined);
      changed.projects[0]!.members.push(member(A1, 'editor'));
      expect((await changed.run())![0]).to.deep.equal({ id: 'kb-p1', heirRole: 'WRITER' });
      expect(changed.projects[0]!.members).to.deep.equal([member(A2, 'editor'), member(A1, 'editor')]);
    });
  });

  // The graph half of the same order: test_user_handover.py, "a_project_opened_first_by_the_heir". The two meet in the
  // body that makes the collection and in what the restore's event names.
  it('files of a project first opened by the heir come back with the project', async () => {
    install([{ _id: A1, createdAt: new Date(1) }]);
    const project = {
      _id: 'p1', orgId: ORG, userId: U, visibility: 'private', linkedKnowledgeBaseId: null as string | null, members: [] as object[],
    };
    setProjectRepository({
      ...NOTED,
      list: async (_o: string, who: string, q: { scope: string; skip: number }) => ({
        rows: project.userId === who && q.scope === 'mine' && q.skip === 0 ? [{ ...project }] : [], total: 1,
      }),
      transferOwner: async (_o: string, from: string, to: string, ids?: string[]) => {
        if (project.userId !== from || (ids && !ids.includes('p1'))) return [];
        project.userId = to;
        return ['p1'];
      },
      getLive: async () => ({ ...project }),
      claimLinkedKb: async (_id: string, before: string | null, kbId: string) => {
        if (project.linkedKnowledgeBaseId !== before) return false;
        project.linkedKnowledgeBaseId = kbId;
        return true;
      },
      listWithLinkedKb: async (_o: string, ids: string[]) => (ids.includes('p1') && project.linkedKnowledgeBaseId ? [{ ...project }] : []),
    } as never);
    const exec = sinon.stub(connectorUtils, 'executeConnectorCommand').resolves({ statusCode: 201, data: { id: 'kb-p' } } as never);
    try {
      const removal = await deactivateUser(ORG, U, { actorUserId: A1, reason: 'delete' });
      expect(removal).to.deep.equal({ heirUserId: A1, handedOverProjects: ['p1'], heirProjectRoles: [] });

      await ProjectKnowledgeBaseService.ensureLinkedKb({ connectorBackend: 'http://kb' } as never, {}, ORG, 'p1');
      expect(exec.args.map((a) => a[3])).to.deep.equal([{ name: 'project:p1', isHidden: true, ownerUserId: A1 }]);

      const returned = await giveBackProjects(ORG, U, { ...removal, heirUserId: A1, restoredAt: 7 });
      expect(project.userId).to.equal(U);
      expect(returned).to.deep.equal([{ id: 'kb-p', heirRole: null }]);
    } finally {
      exec.restore();
    }
  });

  it('a hand-over and a give-back of dashboards each leave one audit line with the person and how many, none for none', async () => {
    const written = sinon.stub(auditService, 'audit');
    const removed = { _id: U, orgId: ORG, email: 'u@x', isDeleted: true, deletedAt: new Date(5), purge: { heirUserId: A1 } } as UserDto;
    const users = { holdLiveAdmin: async () => true, withAdminLease: async (_o: string, fn: (lease: object) => unknown) => fn({ confirm: async () => leased }), holdRemoved: async () => removed.purge, holdOpenRestore: async () => true };
    let leased = true;
    setUserRepository(users as never);
    // each answer one step, 0 when none is left
    let steps: Array<number | Error> = [];
    const step = async (): Promise<number> => {
      const next = steps.shift() ?? 0;
      if (typeof next !== 'number') throw next;
      return next;
    };
    setDashboardRepository(noDashboards({ list: async () => ({ rows: [], total: 3 }), handOver: step, giveBack: step }));
    try {
      steps = [2, 1];
      expect(await handOverDashboards(removed, false)).to.equal(3);
      steps = [2, 1];
      expect(await giveBackDashboards(ORG, U, { heirUserId: A1, restoredAt: 7 })).to.equal(true);
      await handOverDashboards(removed, false);
      await giveBackDashboards(ORG, U, { heirUserId: A1, restoredAt: 7 });
      const line = { target: U, targetIsUser: true, outcome: 'success', count: 3 };
      expect(written.args).to.deep.equal([['dashboard.hand_over', line], ['dashboard.give_back', line]]);
      steps = [3, new Error('store down')];
      expect(await handOverDashboards(removed, false).catch((e: Error) => e.message)).to.equal('store down');
      expect(written.args[2], 'what had moved before it failed').to.deep.equal(['dashboard.hand_over', line]);
      steps = [3];
      leased = false;
      expect(await handOverDashboards(removed, false).catch((e: Error) => e.message), 'the lease of the admins was lost').to.equal('The admins of the organisation are being changed');
      expect(steps, 'no step was taken').to.deep.equal([3]);
    } finally {
      written.restore();
    }
  });

  it('without transactions, a give-back that finds the person removed again hands what it took to the new heir', async () => {
    const calls: string[] = [];
    const removed = { _id: U, orgId: ORG, email: 'u@x', isDeleted: true, deletedAt: new Date(5), purge: { heirUserId: A1 } } as UserDto;
    const run = async (now: UserDto, open: boolean[]): Promise<boolean> => {
      calls.length = 0;
      setUserRepository({
        getAny: async () => now,
        holdOpenRestore: async () => open.shift() ?? false,
        holdRemoved: async () => now.purge,
        holdLiveAdmin: async () => true,
        withAdminLease: async (_o: string, fn: (lease: object) => unknown) => fn({ confirm: async () => true }),
      } as never);
      const left: Record<string, number> = { giveBack: 2, handOver: 2 };
      const step = (name: string) => async (...args: unknown[]): Promise<number> => {
        calls.push(`${name} ${args.slice(1, name === 'handOver' ? 3 : 2).join('->')}`);
        const n = left[name] ?? 0;
        left[name] = 0;
        return n;
      };
      setDashboardRepository(noDashboards({ list: async () => ({ rows: [], total: 2 }), giveBack: step('giveBack'), handOver: step('handOver') }));
      return giveBackDashboards(ORG, U, { heirUserId: A2, restoredAt: 7 });
    };
    expect(await run(removed, [true, false])).to.equal(false);
    expect(calls).to.deep.equal([`giveBack ${U}`, `handOver ${U}->${A1}`, `handOver ${U}->${A1}`]);
    expect(await run({ ...removed, isDeleted: false }, [true, false]), 'the restore was ended by somebody else').to.equal(false);
    expect(calls).to.deep.equal([`giveBack ${U}`]);
    expect(await run({ ...removed, purge: { heirUserId: A1, requestedAt: 9 } }, [true, false]), 'the purge has it').to.equal(false);
    expect(calls).to.deep.equal([`giveBack ${U}`]);
    expect(await run(removed, [true, true])).to.equal(true);
    expect(calls).to.deep.equal([`giveBack ${U}`, `giveBack ${U}`]);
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
    expect(calls.some((c) => c.startsWith('apps->') || c.startsWith('projects->') || c.startsWith('dashboards'))).to.equal(false);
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

  describe('the client_credentials apps the person created, service-account ones included', () => {
    const APPS = [{ _id: 'app-bound', clientId: 'c-bound' }, { _id: 'app-2', clientId: 'c-2' }];

    function withApps(opts: { failFor?: string; revokeFails?: boolean } = {}) {
      const calls = install([{ _id: A1, createdAt: new Date(1) }]);
      const secrets: string[] = [];
      setOAuthAppRepository({
        listClientCredentialsAppsCreatedBy: async () => APPS,
        updateOwned: async (_o: string, owner: string, id: string, patch: { clientSecretEncrypted: string }) => {
          if (id === opts.failFor) throw new Error('store down');
          secrets.push(patch.clientSecretEncrypted);
          calls.push(`secret replaced:${id}:${owner}`);
          return {};
        },
        listClientIdsActingAsCreator: async () => [],
        softDeleteActingAsCreator: async () => void calls.push('appsActingAsUser'),
        transferCreatedBy: async (_o: string, _f: string, to: string) => void calls.push(`apps->${to}`),
      } as never);
      let n = 0;
      sinon.stub(configCipher, 'configCipher').returns({ encrypt: (s: string) => `enc:${s}:${++n}`, decrypt: (s: string) => s });
      sinon.stub(tokenServiceProvider, 'resolveOAuthTokenService').returns({
        revokeAllTokensForApp: async (clientId: string) => {
          if (opts.revokeFails) throw new Error('redis down');
          calls.push(`tokens revoked:${clientId}`);
        },
      } as never);
      return { calls, secrets };
    }
    afterEach(() => sinon.restore());

    it('a suspend gives each a secret nobody has and revokes its tokens', async () => {
      const { calls, secrets } = withApps();
      await deactivateUser(ORG, U, { actorUserId: null, reason: 'suspend' });
      expect(calls).to.include.members([`secret replaced:app-bound:${U}`, 'tokens revoked:c-bound', `secret replaced:app-2:${U}`, 'tokens revoked:c-2']);
      expect(new Set(secrets).size).to.equal(2);
      for (const s of secrets) expect(s).to.match(/^enc:[0-9a-f]{64}:/);
    });

    it('a delete replaces them before the apps move to the heir', async () => {
      const { calls } = withApps();
      await deactivateUser(ORG, U, { actorUserId: A1, reason: 'delete' });
      expect(calls.indexOf(`secret replaced:app-2:${U}`)).to.be.within(0, calls.indexOf(`apps->${A1}`) - 1);
    });

    it('a secret that cannot be replaced fails the hand-over, after the other apps were tried', async () => {
      const { calls } = withApps({ failFor: 'app-bound' });
      const error = await handOverUserApps(ORG, U, A1).then(() => null, (e: Error) => e.message);
      expect(error).to.equal('store down');
      expect(calls).to.include(`secret replaced:app-2:${U}`);
      expect(calls.some((c) => c.startsWith('apps->'))).to.equal(false);
    });

    it('a failed token revocation is logged and the rest goes on', async () => {
      const { secrets } = withApps({ revokeFails: true });
      await rotateCreatorClientSecrets(ORG, U);
      expect(secrets).to.have.length(2);
    });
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
