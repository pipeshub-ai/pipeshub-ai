import { createHash } from 'node:crypto';
import type { NextFunction, Request, RequestHandler, Response } from 'express';
import { TooManyRequestsError } from '../errors/http.errors';
import type { Logger } from '../services/logger.service';
import type { RedisService } from '../services/redis.service';

const HOUR_MS = 3_600_000;
/** Invitations one person may send in an hour, counted by recipient: `INVITE_MAILS_PER_HOUR` or this. */
export const DEFAULT_INVITE_MAILS_PER_HOUR = 5_000;
/** Invitations to one address in an hour, whoever sends them. */
export const INVITE_MAILS_PER_ADDRESS_PER_HOUR = 10;

export function inviteMailsPerHour(): number {
  const parsed = Number(process.env.INVITE_MAILS_PER_HOUR);
  return Number.isFinite(parsed) && parsed > 0
    ? parsed
    : DEFAULT_INVITE_MAILS_PER_HOUR;
}

/** What an invitation request sends: how many mails, and to whom. */
export interface InviteMail {
  count: number;
  to: readonly string[];
}

/**
 * Bounds the invitation mail one person can send through the organisation's mail server. Any member may invite any
 * address, with a name of their choice in the mail, so without it a member could flood an inbox or spend the
 * organisation's mail reputation. Recipients are counted, not requests: one request carries up to a thousand. The
 * counters live in Redis for every replica, with a hash of the address. If Redis cannot be reached the invitation goes
 * ahead and the failure is logged, as with the other limits on mail.
 */
export function createInviteMailLimiter(
  redis: Pick<RedisService, 'increment'>,
  logger: Logger,
  mailOf: (req: Request) => InviteMail | Promise<InviteMail>,
): RequestHandler {
  return async (
    req: Request,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    let refusal: string | undefined;
    let bucketEnds = 0;
    const counted: [key: string, by: number][] = [];
    const add = async (key: string, by: number): Promise<number> => {
      const total = await redis.increment(key, { ttl: 7200, by });
      counted.push([key, by]);
      return total;
    };
    try {
      const { user } = req as Request & {
        user?: { userId?: unknown; orgId?: unknown };
      };
      const { count, to } = await mailOf(req);
      if (count < 1) {
        next();
        return;
      }
      const hour = Math.floor(Date.now() / HOUR_MS);
      bucketEnds = (hour + 1) * HOUR_MS;
      const keyOf = (name: string): string =>
        `rl:invite:${name}:${String(hour)}`;
      const sent = await add(keyOf(`by:${String(user?.userId)}`), count);
      const limit = inviteMailsPerHour();
      if (sent > limit) {
        refusal = `Nobody was invited: one person can send ${String(limit)} invitations an hour, and this would go over it. Invite fewer people, or try again later.`;
      } else {
        // Every address of a long list too: one could be hidden among many others.
        const addresses = new Set(
          to.map((address) => address.trim().toLowerCase()),
        );
        const counts = await Promise.all(
          [...addresses].map((address) => {
            const digest = createHash('sha256')
              .update(`${String(user?.orgId)}|${address}`)
              .digest('hex')
              .slice(0, 32);
            return add(keyOf(`to:${digest}`), 1);
          }),
        );
        if (counts.some((n) => n > INVITE_MAILS_PER_ADDRESS_PER_HOUR)) {
          // It does not name the address: that would tell the sender whom other people have been inviting.
          refusal =
            addresses.size > 1
              ? `Nobody was invited: an address in this list has already had ${String(INVITE_MAILS_PER_ADDRESS_PER_HOUR)} invitations this hour, the most one address can get. Try again later, or invite people in smaller lists.`
              : `The invitation was not sent: this address has already had ${String(INVITE_MAILS_PER_ADDRESS_PER_HOUR)} invitations this hour, the most one address can get. Try again later.`;
        }
      }
    } catch (error) {
      logger.error('The limit on invitation mail could not be checked', {
        error: error instanceof Error ? error.message : String(error),
      });
    }
    if (refusal !== undefined) {
      // Nothing was sent: what this request counted is given back.
      await Promise.all(
        counted.map(([key, by]) =>
          redis.increment(key, { ttl: 7200, by: -by }),
        ),
      ).catch((error: unknown) => {
        logger.error('A refused invitation stays counted', {
          error: error instanceof Error ? error.message : String(error),
        });
      });
      logger.warn('Rate limit exceeded for invitation mail');
      res.setHeader(
        'Retry-After',
        String(Math.max(0, Math.ceil((bucketEnds - Date.now()) / 1000))),
      );
      next(new TooManyRequestsError(refusal));
      return;
    }
    next();
  };
}
