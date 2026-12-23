import { randomUUID } from 'crypto';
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
      this.redisService.set(`session:${token}`, session, {
        ttl: SESSION_EXPIRY,
      }),
    );

    return session;
  }

  async getSession(token: string): Promise<SessionData | null> {
    if (!this.redisService)
      throw new RedisServiceNotInitializedError('Redis service is not initialized.');

    return await whileStoreAnswers(
      this.redisService.get<SessionData>(`session:${token}`),
    );
  }

  async updateSession(session: SessionData): Promise<void> {
    if (!this.redisService)
      throw new RedisServiceNotInitializedError('Redis service is not initialized.');

    await whileStoreAnswers(
      this.redisService.set(`session:${session.token}`, session, {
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

    await whileStoreAnswers(this.redisService.delete(`session:${token}`));
  }

  async extendSession(token: string): Promise<void> {
    if (!this.redisService)
      throw new Error('Redis service is not initialized.');

    await this.redisService.increment(`session:${token}`, {
      ttl: SESSION_EXPIRY,
    });
  }
}
