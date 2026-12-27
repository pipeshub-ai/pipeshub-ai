/**
 * The real `UserController.deleteUser` against a real user store, parked between its member check and its removal, for
 * the store suites that race it against a promotion or an invite. Activity, groups, project memberships and events are
 * no-ops, since none of them decides a role; the token, app and project hand-over runs against the configured stores.
 * The read of the person's projects is the gate: it runs after the member check, so everything raced in while it is
 * parked lands before `markDeleted`.
 */
import sinon from 'sinon';
import type { UserController } from '../../src/modules/user_management/controller/users.controller';
import { getGroupRepository, setGroupRepository, type GroupRepository } from '../../src/libs/repositories/group';
import { setActivityRepository } from '../../src/libs/repositories/activity';
import { setUserRepository, type UserRepository } from '../../src/libs/repositories/user';
import { setSessionFamilyRepository } from '../../src/libs/repositories/session-family';
import { setOAuthTokenRepository } from '../../src/libs/repositories/oauth-token';
import { setOAuthAppRepository } from '../../src/libs/repositories/oauth-app';
import { setDelegationRepository } from '../../src/libs/repositories/delegation';
import { setDashboardRepository } from '../../src/libs/repositories/dashboard';
import { setProjectRepository } from '../../src/libs/repositories/project';
import { ProjectService } from '../../src/modules/projects/services/project.service';
import { ProjectFileAccessService } from '../../src/modules/user_management/services/project-file-access.service';
import { noopInviteActivity, noopInviteGroups, raceController } from './admin-invite-race';

/** What the delete answered: `refused` carries the error it passed to `next`. */
export type DeleteOutcome = { status: 'deleted' } | { status: 'refused'; error: unknown };

/** A delete parked after its member check: `parked` resolves there, `release()` lets it go on to the removal. */
export interface ParkedDelete {
  parked: Promise<void>;
  release(): void;
  done: Promise<DeleteOutcome>;
}

export interface DeleteRace {
  start(orgId: string, actorId: string, targetId: string): ParkedDelete;
  /** Puts the default stores back. */
  restore(): void;
}

/** A promise the test opens when it chooses. */
export const gate = (): { opened: Promise<void>; open: () => void } => {
  let open!: () => void;
  const opened = new Promise<void>((resolve) => {
    open = resolve;
  });
  return { opened, open };
};

/** The stores the delete's hand-over reaches, re-picked for the suite's `DOC_STORE` (an earlier suite may have cached another). */
const repickHandOverStores = (): void => {
  setSessionFamilyRepository();
  setOAuthTokenRepository();
  setOAuthAppRepository();
  setDelegationRepository();
  setProjectRepository();
  setDashboardRepository();
};

/** Installs the no-op side stores (an invite's too) with the gate. One delete at a time. */
export function deleteRace(rsAvailable: boolean): DeleteRace {
  repickHandOverStores();
  let current: { park: () => void; release: Promise<void> } | undefined;
  setGroupRepository({ ...noopInviteGroups, removeFromAll: async () => undefined } as never);
  setActivityRepository({ ...noopInviteActivity, record: async () => undefined } as never);
  const projectStubs = [
    sinon.stub(ProjectFileAccessService, 'endForRemoval').callsFake(async () => {
      current?.park();
      await current?.release;
      return [];
    }),
    sinon.stub(ProjectFileAccessService, 'endForRestore').resolves(),
    sinon.stub(ProjectFileAccessService, 'giveBack').resolves(true),
    sinon.stub(ProjectService, 'removeUserFromAllProjects').resolves(),
  ];
  const controller = raceController(rsAvailable) as unknown as {
    deleteUser: UserController['deleteUser'];
  };

  return {
    start(orgId, actorId, targetId) {
      const parked = gate();
      const release = gate();
      current = { park: parked.open, release: release.opened };
      let outcome: DeleteOutcome = { status: 'refused', error: new Error('deleteUser answered nothing') };
      const done = controller
        .deleteUser(
          { user: { orgId, userId: actorId, _id: actorId }, params: { id: targetId }, query: {}, ip: '127.0.0.1', headers: {} } as never,
          { json: () => { outcome = { status: 'deleted' }; } } as never,
          ((error?: unknown) => { outcome = { status: 'refused', error }; }) as never,
        )
        .then(() => outcome);
      return { parked: parked.opened, release: release.open, done };
    },
    restore() {
      current = undefined;
      for (const stub of projectStubs) stub.restore();
      setGroupRepository();
      setActivityRepository();
      repickHandOverStores();
    },
  };
}

/** Runs `fn` with the group store `real`, in a suite whose race has replaced it with a no-op. */
export async function withGroupStore(real: GroupRepository, fn: () => Promise<void>): Promise<void> {
  const stubbed = getGroupRepository();
  setGroupRepository(real);
  try {
    await fn();
  } finally {
    setGroupRepository(stubbed);
  }
}

/** Installs `real` as the user store with `method` parked the first time it returns (or is called), until `release()`. */
export function parkAfter(
  real: UserRepository,
  method: 'listByEmails' | 'restoreByEmails' | 'markDeleted' | 'holdLiveAdmin' | 'getAny',
  when: 'before' | 'after' = 'after',
): { reached: Promise<void>; release(): void } {
  const reached = gate();
  const released = gate();
  let parked = false;
  setUserRepository(new Proxy(real, {
    get: (t, k: keyof UserRepository) => (k === method
      ? async (...args: unknown[]) => {
        const run = () => (t[k] as (...a: unknown[]) => Promise<unknown>).apply(t, args);
        if (parked) return run();
        parked = true;
        const out = when === 'after' ? await run() : undefined;
        reached.open();
        await released.opened;
        return when === 'after' ? out : run();
      }
      : (t[k] as (...x: unknown[]) => unknown).bind(t)),
  }) as UserRepository);
  return { reached: reached.opened, release: released.open };
}

/** Polls `seen` until it is true; fails loudly after `ms` instead of hanging the suite. */
export async function waitUntil(what: string, seen: () => Promise<boolean>, ms = 5000): Promise<void> {
  const deadline = Date.now() + ms;
  while (!(await seen())) {
    if (Date.now() > deadline) throw new Error(`timed out waiting until ${what}`);
    await new Promise((resolve) => setTimeout(resolve, 10));
  }
}
