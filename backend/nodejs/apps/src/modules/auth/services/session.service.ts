import { createHash, randomUUID } from 'crypto';
import { injectable, inject } from 'inversify';
import { ICacheService } from '../../../libs/services/cache/cacheService.interface';
import { withCause } from '../../../libs/errors/base.error';
import { ServiceUnavailableError } from '../../../libs/errors/http.errors';
import { RedisServiceNotInitializedError } from '../../../libs/errors/redis.errors';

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

  async completeAuthentication(session: SessionData): Promise<void> {
    if (!session.token) {
      throw new Error('Session token is missing');
    }

    session.isAuthenticated = true;
    await this.deleteSession(session.token);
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
