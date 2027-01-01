import { AIServiceCommand } from '../../../libs/commands/ai_service/ai.service.command';
import { HttpMethod } from '../../../libs/enums/http-methods.enum';
import { handleBackendError } from '../../../libs/errors/backend-error';
import { BaseError } from '../../../libs/errors/base.error';
import type { AuthenticatedUserRequest } from '../../../libs/middlewares/types';
import { forTheClientOnly } from '../refusals';
import type { AppConfig } from '../../tokens_manager/config/config';

/**
 * Longer than the query service's own longest answer (20 s): it says itself, at a time of its choosing, that a tile was too
 * slow. Nobody shortens the wait, not even a client that left: when an answer comes must not depend on who asks.
 */
export const TILE_WAIT_MS = 25_000;

/**
 * The same for what the tiles count, in words, which the service says within 3 s. A page waits for it before it shows
 * anything, so a service that hangs must not hold a dashboard back for long.
 */
export const DESCRIBE_WAIT_MS = 6_000;

const OPERATION = 'count the tiles of a dashboard';

type Json = Record<string, unknown>;
type Requester = Pick<AuthenticatedUserRequest, 'headers'>;

export interface TileDescription extends Json {
  tiles: Array<{
    tile: string | number;
    status: string;
    reason?: string;
    sentence?: unknown;
  }>;
  /** What the definition names by a key, each with its name; null for what the person cannot see. */
  names?: unknown;
}

const isObject = (value: unknown): value is Json =>
  value !== null && typeof value === 'object' && !Array.isArray(value);

/**
 * The query service's tile routes, the only way to a number: it counts as the person whose token is passed on. Nothing is
 * kept here, and nothing is sent twice.
 */
export class TileService {
  constructor(private readonly config: Pick<AppConfig, 'aiBackend'>) {}

  /** What each tile counts, in words, and how the tiles are to be asked for. */
  describe(from: Requester, ask: Json): Promise<TileDescription> {
    return this.ask<TileDescription>(from, 'describe', ask);
  }

  /** What the tiles show now. */
  evaluate(from: Requester, ask: Json): Promise<Json> {
    return this.ask<Json>(from, 'evaluate', ask);
  }

  private async ask<T extends Json>(
    from: Requester,
    route: 'describe' | 'evaluate',
    body: Json,
  ): Promise<T> {
    const { authorization } = from.headers;
    try {
      const answer = await new AIServiceCommand<unknown>({
        uri: `${this.config.aiBackend}/api/v1/dashboard-tiles/${route}`,
        method: HttpMethod.POST,
        headers: {
          'content-type': 'application/json',
          ...(authorization === undefined ? {} : { authorization }),
        },
        body,
        timeoutMs: route === 'describe' ? DESCRIBE_WAIT_MS : TILE_WAIT_MS,
        maxAttempts: 1,
      }).execute();
      const { data } = answer;
      if (
        answer.statusCode === 200 &&
        isObject(data) &&
        Array.isArray(data.tiles)
      )
        return data as T;
      throw refused(answer);
    } catch (error) {
      throw forTheClientOnly(
        handleBackendError(
          // A success that is no JSON is no answer either.
          error instanceof SyntaxError ? refused({ statusCode: 200 }) : error,
          OPERATION,
        ),
        `The query service did not ${OPERATION}`,
      );
    }
  }
}

/**
 * Why the query service says nothing now, whoever asks and whatever they ask about; undefined for a refusal of this person or
 * this question.
 */
export function notNow(
  error: unknown,
): 'unavailable' | 'too_many_requests' | undefined {
  if (!(error instanceof BaseError)) return undefined;
  if (error.statusCode === 429) return 'too_many_requests';
  return [502, 503, 504].includes(error.statusCode) ? 'unavailable' : undefined;
}

/**
 * The refusal in the form `handleBackendError` reads: this service puts its code and details beside its sentence, not in it.
 * An unknown address there means that its own switch is off, which is no word about the dashboard; a success without tiles is no answer.
 */
function refused(answer: {
  statusCode: number;
  data?: unknown;
  msg?: string;
  headers?: unknown;
}): unknown {
  if (answer.statusCode === 404 || answer.statusCode < 400)
    return { statusCode: 503, data: { reasonCode: 'unavailable' } };
  const { detail, details } = isObject(answer.data) ? answer.data : {};
  return isObject(details)
    ? { ...answer, data: { detail: { ...details, message: detail } } }
    : answer;
}
