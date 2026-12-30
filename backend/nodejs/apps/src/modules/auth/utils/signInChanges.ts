import type { NextFunction, Response } from 'express';
import {
  BadRequestError,
  ServiceUnavailableError,
} from '../../../libs/errors/http.errors';

export const SIGN_IN_NEEDS_MAIL =
  "Mail can't be turned off or deleted: emailed codes are the only way some people can sign in here. First add another sign-in method that is set up (password, or single sign-on) in the sign-in settings, then try again.";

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

/**
 * One at a time: a change to the sign-in methods and a change to mail each read what the other writes, so two that
 * overlap could both pass their check. This orders them within one server process only.
 */
export async function oneSignInChangeAtATime<T>(
  change: () => Promise<T>,
): Promise<T> {
  const release = await takeTurn();
  try {
    return await change();
  } finally {
    release();
  }
}

const turns = new WeakMap<Response, () => void>();

/** Called by a handler once its write is stored: what it does after that holds up nobody else. */
export const signInChangeStored = (res: Response): void => {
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
      const release = await takeTurn();
      turns.set(res, release);
      try {
        await check(req);
        await handler(req, res, next);
      } finally {
        release();
      }
    } catch (error) {
      next(error);
    }
  };
