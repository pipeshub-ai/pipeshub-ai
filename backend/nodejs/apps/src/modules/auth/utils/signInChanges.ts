import { AsyncLocalStorage } from 'async_hooks';
import type { NextFunction, Request, Response } from 'express';
import {
  currentOrgContext,
  bindOrgContext,
  detachedInterval,
} from '../../../libs/context/orgContext';
import { ADMIN_LEASE_BUSY_MESSAGE } from '../../../libs/repositories/user/types';
import {
  BadRequestError,
  ServiceUnavailableError,
} from '../../../libs/errors/http.errors';
import {
  type HeldAdminLock,
  ORG_ADMIN_LOCK_BUSY_MESSAGE,
  underOrgAdminLock,
} from '../../user_management/services/org-admin-lock';
import { Logger } from '../../../libs/services/logger.service';
import { underOneLimit } from './signInMethodsThatWork';

export const SIGN_IN_NEEDS_MAIL =
  "Mail can't be turned off or deleted: emailed codes are the only way some people can sign in here. First add another sign-in method that is set up (password, or single sign-on) in the sign-in settings, then try again.";

export const SIGN_IN_PASSWORD_NEEDS_MAIL =
  "Mail can't be turned off or deleted: no administrator has a password yet, and the link to set one is sent by mail. First have an administrator set a password, or add another sign-in method that is set up, then try again.";

export const signInNeedsMail = (
  message = SIGN_IN_NEEDS_MAIL,
): BadRequestError =>
  new BadRequestError(message, { reasonCode: 'sign_in_needs_mail' });

const LOCK_WAIT_MS = 10_000;

let queue: Promise<unknown> = Promise.resolve();

/** Waits for the changes ahead, at most ten seconds, and answers how to let the next one in. */
async function takeTurn(): Promise<() => void> {
  const ahead = queue;
  let release!: () => void;
  const held = new Promise<void>((resolve) => {
    release = resolve;
  });
  queue = ahead.then(() => held);
  let timer: NodeJS.Timeout | undefined;
  const free = await Promise.race([
    ahead.then(() => true),
    new Promise<boolean>((resolve) => {
      timer = setTimeout(resolve, LOCK_WAIT_MS, false);
    }),
  ]);
  clearTimeout(timer);
  if (free) return release;
  release();
  throw new ServiceUnavailableError(
    'Another change to the sign-in or mail settings is still being saved, so nothing was changed. Try again in a moment.',
  );
}

export interface SignInChangeLock {
  rsAvailable: boolean;
  /** Every organization whose ways in a change made for `orgId` can take away, itself included. */
  organizations(orgId: string): Promise<readonly string[]>;
}

let across: SignInChangeLock | undefined;

/** app.ts installs it at start-up: what orders these changes between server processes. No argument removes it (tests). */
export const setSignInChangeLock = (lock?: SignInChangeLock): void => {
  across = lock;
};

/** How often a held lock is renewed, where it is a lease that ends by itself. */
export const signInLockTiming = { renewMs: 10_000 };

/** The lock of the turn under way, and the look at it that follows a write. */
interface Watched extends HeldAdminLock {
  look(): Promise<void>;
}

const holding = new AsyncLocalStorage<Watched>();

/** One request's: what it changes, who asked, and whether its answer has to ask for a check. */
const notice = new AsyncLocalStorage<{
  change: string;
  /** Read when needed: the marker runs before the person is known. */
  person: () => string | undefined;
  advised: boolean;
}>();

/**
 * On the routes that change sign-in: an answer says `signInCheckAdvised` when the lock was lost while the change was
 * being written.
 */
export function reportsLostSignInLock(
  req: Request,
  res: Response,
  next: NextFunction,
): void {
  const seen = {
    change: `${req.method} ${req.baseUrl}${req.path}`,
    person: (): string | undefined => {
      const { user } = req as { user?: { userId?: unknown } };
      return typeof user?.userId === 'string' ? user.userId : undefined;
    },
    advised: false,
  };
  const json = res.json.bind(res);
  res.json = (body: unknown) =>
    json(
      seen.advised &&
        res.statusCode < 300 &&
        typeof body === 'object' &&
        body !== null &&
        !Array.isArray(body)
        ? { ...body, signInCheckAdvised: true }
        : body,
    );
  notice.run(seen, () => next());
}

/** Right before a write of a sign-in change: refuses when its lock can no longer be relied on. */
export async function confirmSignInLock(): Promise<void> {
  const held = holding.getStore();
  if (held && !(await held.confirm())) {
    throw new ServiceUnavailableError(ORG_ADMIN_LOCK_BUSY_MESSAGE);
  }
}

/**
 * After the write of a sign-in change, before its answer. A store can end a lock between the question before a write
 * and the end of that write, which nothing can prevent: the change stands, and is reported for someone to check.
 */
export const lookAtSignInLock = (): Promise<void> =>
  holding.getStore()?.look() ?? Promise.resolve();

interface Turn {
  run<T>(change: () => Promise<T>): Promise<T>;
  release(): void;
}

/** The lock as a change asks it and looks at it again, and its release once nothing is left to look at. */
function watchedLock(
  lock: HeldAdminLock,
  orgId: string,
  end: () => void,
): { held: Watched; release: () => void } {
  let wrote = false;
  let looking: Promise<void> | undefined;
  let released = false;
  const look = (): Promise<void> => {
    if (!wrote) return looking ?? Promise.resolve();
    wrote = false;
    looking = lock
      .confirm()
      .catch(() => false)
      .then((kept) => {
        if (kept) return;
        const seen = notice.getStore();
        if (seen) seen.advised = true;
        Logger.getInstance().error(
          'The organization admin lock was lost during a sign-in change, so another sign-in change may have been saved at the same moment; check that people can still sign in',
          {
            orgId,
            userId: seen?.person(),
            at: new Date().toISOString(),
            change: seen?.change,
          },
        );
      });
    return looking;
  };
  return {
    held: {
      confirm: async () => {
        const kept = await lock.confirm();
        wrote ||= kept;
        return kept;
      },
      look,
    },
    release: () => {
      if (released) return;
      released = true;
      if (!wrote && !looking) end();
      else void look().finally(end);
    },
  };
}

/**
 * A lease another server holds is refused in the store's words, which do not say what became of the save; nothing of
 * it has run yet.
 */
const toldToTryAgain = (error: unknown): Error =>
  error instanceof ServiceUnavailableError &&
  error.message === ADMIN_LEASE_BUSY_MESSAGE
    ? new ServiceUnavailableError(ORG_ADMIN_LOCK_BUSY_MESSAGE, {
        retryAfter: '5',
      })
    : (error as Error);

/** The organizations' admin lock, held until it is freed. */
async function holdAdminLock(
  lock: SignInChangeLock,
  orgId: string,
): Promise<{ held: HeldAdminLock; free: () => void }> {
  const ids = await lock.organizations(orgId);
  let free!: () => void;
  const freed = new Promise<void>((resolve) => {
    free = resolve;
  });
  return new Promise((resolve, reject) => {
    underOrgAdminLock(ids, lock.rsAvailable, async (held) => {
      // The renewal is part of this change, so it runs as the change's organization, not as the timer's own root.
      const renewal = detachedInterval(
        bindOrgContext(() => {
          // What the renewal finds is asked again before the write.
          void held.confirm().catch(() => false);
        }),
        signInLockTiming.renewMs,
        { keepAlive: true },
      );
      resolve({ held, free });
      try {
        await freed;
      } finally {
        clearInterval(renewal);
      }
    }).catch((error: unknown) => {
      reject(toldToTryAgain(error));
    });
  });
}

/**
 * One at a time: a change to the sign-in methods, a change to mail and a change to an administrator each read what the
 * others write, so two that overlap could both pass their check. In this process they take turns; between processes
 * they hold the admin lock of every organization the change reaches, and what it judges is read while it is held.
 */
async function takeSignInTurn(orgId?: string): Promise<Turn> {
  const release = await takeTurn();
  if (!across) return { run: (change) => underOneLimit(change), release };
  try {
    const changed = orgId ?? String(currentOrgContext().orgId);
    const { held, free } = await holdAdminLock(across, changed);
    const watched = watchedLock(held, changed, () => {
      free();
      release();
    });
    return {
      run: (change) =>
        holding.run(watched.held, async () => {
          try {
            return await underOneLimit(change);
          } finally {
            await watched.held.look();
          }
        }),
      release: watched.release,
    };
  } catch (error) {
    release();
    throw error;
  }
}

/** `orgId`: whose settings change, when it is not the organization of the request. */
export async function oneSignInChangeAtATime<T>(
  change: () => Promise<T>,
  orgId?: string,
): Promise<T> {
  const turn = await takeSignInTurn(orgId);
  try {
    return await turn.run(change);
  } finally {
    turn.release();
  }
}

const turns = new WeakMap<Response, () => void>();

/** Called by a handler once its write is stored: what it does after that holds up nobody else. */
export const signInChangeStored = async (res: Response): Promise<void> => {
  await lookAtSignInLock();
  turns.get(res)?.();
};

/** A route that can stop mail from being sent: `check` refuses it, and nothing else changes sign-in until it is stored. */
export const afterSignInCheck =
  <Req>(
    check: (req: Req) => Promise<void>,
    handler: (req: Req, res: Response, next: NextFunction) => Promise<void>,
  ) =>
  async (req: Req, res: Response, next: NextFunction): Promise<void> => {
    try {
      const turn = await takeSignInTurn();
      turns.set(res, () => turn.release());
      try {
        await turn.run(async () => {
          await check(req);
          await confirmSignInLock();
          await handler(req, res, next);
        });
      } finally {
        turn.release();
      }
    } catch (error) {
      next(error);
    }
  };
