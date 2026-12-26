import { createHash, randomUUID } from 'crypto';
import { injectable, inject } from 'inversify';
import { ICacheService } from '../../../libs/services/cache/cacheService.interface';
import { withCause } from '../../../libs/errors/base.error';
import { ServiceUnavailableError } from '../../../libs/errors/http.errors';
import { RedisServiceNotInitializedError } from '../../../libs/errors/redis.errors';
import { getCredentialRepository } from '../../../libs/repositories/credential';

export interface SessionData {
  token?: string;
  userId: string;
  email: string;
  isAuthenticated?: boolean;
  [key: string]: any; // Allows additional properties
}
const SESSION_EXPIRY = 3600; // 1 hour in seconds

/** The token signs in, and a key's name can be read where its value cannot (SCAN, MONITOR): only its hash is in it. */
const sessionKey = (token: string): string =>
  `session:${createHash('sha256').update(token).digest('hex')}`;

/** A sign-in cannot go on while the session store is away: a 503 that says to try again, not a failure of ours. */
const whileStoreAnswers = async <T>(work: Promise<T>): Promise<T> => {
  try {
    return await work;
  } catch (error) {
    throw withCause(
      new ServiceUnavailableError(
        'This part of PipesHub is briefly unavailable. Please try again in 5 seconds.',
        { retryAfter: '5' },
      ),
      error,
    );
  }
};

@injectable()
export class SessionService {
  constructor(
    @inject('RedisService') private redisService: ICacheService,
  ) {}

  async createSession(
    sessionData: { userId: string; email: string } & Partial<SessionData>,
  ): Promise<SessionData> {
    if (!this.redisService)
      throw new RedisServiceNotInitializedError('Redis service is not initialized.');

    const token = randomUUID();
    const session: SessionData = { ...sessionData, token };
    await whileStoreAnswers(
      this.redisService.set(sessionKey(token), session, {
        ttl: SESSION_EXPIRY,
      }),
    );

    return session;
  }

  async getSession(token: string): Promise<SessionData | null> {
    if (!this.redisService)
      throw new RedisServiceNotInitializedError('Redis service is not initialized.');

    return await whileStoreAnswers(
      this.redisService.get<SessionData>(sessionKey(token)),
    );
  }

  async updateSession(session: SessionData): Promise<void> {
    if (!this.redisService)
      throw new RedisServiceNotInitializedError('Redis service is not initialized.');

    if (!session.token) {
      throw new Error('Session token is missing');
    }
    await whileStoreAnswers(
      this.redisService.set(sessionKey(session.token), session, {
        ttl: SESSION_EXPIRY,
      }),
    );
  }

  /**
   * Ends every sign-in, whichever method its last step used. With the *account* signed in, its earlier wrong attempts no
   * longer count.
   */
  async completeAuthentication(
    session: SessionData,
    account?: { userId: string; orgId: string },
  ): Promise<void> {
    if (!session.token) {
      throw new Error('Session token is missing');
    }

    session.isAuthenticated = true;
    await this.deleteSession(session.token);
    if (account) {
      await this.clearCredentialAttempts(account.userId, account.orgId);
    }
  }

  private async clearCredentialAttempts(
    userId: string,
    orgId: string,
  ): Promise<void> {
    const credential = await getCredentialRepository().find(userId, orgId);
    const count = credential?.wrongCredentialCount ?? 0;
    // Only while the count still reads this and the account is not locked, as at every finished sign-in: an attempt made
    // meanwhile changes the count and stays counted (unless another was given back in the same moment).
    if (count > 0) {
      await getCredentialRepository().releaseAttempt(userId, orgId, count);
    }
  }

  async deleteSession(token: string): Promise<void> {
    if (!this.redisService)
      throw new Error('Redis service is not initialized.');

    await whileStoreAnswers(this.redisService.delete(sessionKey(token)));
  }

  async extendSession(token: string): Promise<void> {
    if (!this.redisService)
      throw new Error('Redis service is not initialized.');

    await this.redisService.increment(sessionKey(token), {
      ttl: SESSION_EXPIRY,
    });
  }
}
