import { getRequestContext } from '../context/request-context';
import { AuthMethodType } from '../../modules/auth/types/auth-method';
import {
  EVENT_NAME,
  isPipesHubId,
  isTeamId,
  Logger,
  SCOPE_LIST,
  shownIdentity,
  SNAKE_TOKEN,
} from './logger.service';

/** `partial`: one step of a multi-step decision passed and more are required. */
export type AuditOutcome = 'success' | 'partial' | 'failure';

export interface AuditFields {
  /** Who acted (a user id). Defaults to the request's verified user. */
  actor?: string;
  /** What was acted on (an id). */
  target?: string;
  /** The target is a user, so it is shown the way user ids are (a provider may hash or hide it). */
  targetIsUser?: boolean;
  /** The target is a team, whose id may be the org's All team (`all_<org id>`). */
  targetIsTeam?: boolean;
  /** The org, used only when the request has none yet (before sign-in). */
  org?: string;
  outcome: AuditOutcome;
  /** Why, as a snake_case code (`bad_password`, `locked`), never free text. */
  reason?: string;
  /** The sign-in method (`password`, `google`); anything that is not one is shown as `other`. */
  authMethod?: string;
  /** The group a membership line is about (shown as `group_id`); the target is the user. */
  group?: string;
  /** The team a membership line is about (shown as `team_id`); the target is the user. */
  team?: string;
  /** The service-account key a line is about (shown as `key_id`): its record id, never the key. */
  key?: string;
  /** The scopes a key was issued with; anything that is not a scope name is shown as `other`. */
  scopes?: readonly string[];
  /** The version of the target a change made. */
  version?: number;
  /** Where what was saved came from, as a snake_case code (`proposal`, `page`). */
  origin?: string;
  /** How many things the event was about, when it names none of them. */
  count?: number;
}

const INVALID_EVENT = 'audit.invalid_event';
const AUTH_METHODS: ReadonlySet<string> = new Set(
  Object.values(AuthMethodType),
);
const REFUSAL = Symbol('auditRefusal');

/** A value that is not an id PipesHub issued is rejected, never cleaned: an email must not reach the line in any form. */
const asId = (
  value: string | undefined,
  isId: (v: unknown) => v is string = isPipesHubId,
): string | null | undefined =>
  value === undefined ? undefined : isId(value) ? value : null;

/** Sorted, without repeats; `other` when any entry is not a scope name. */
const shownScopes = (scopes: readonly string[]): string => {
  const joined = [...new Set(scopes)].sort().join(',');
  return SCOPE_LIST.test(joined) ? joined : 'other';
};

/** A user id as the provider shows user ids; null when it hides them. */
const shownUser = (userId: string | null | undefined): string | null =>
  typeof userId === 'string'
    ? (shownIdentity({ user_id: userId }).user_id ?? null)
    : null;

/**
 * One INFO line on the `audit` logger for a security event, always with the
 * same keys (actor, target, outcome, reason; missing ones are null), so the
 * events can be filtered and counted. `event` is dotted lowercase
 * (`auth.sign_in`, `user.role.change`). Follows LOG_LEVEL like every line.
 */
export function audit(event: string, fields: AuditFields): void {
  const actorId =
    fields.actor === undefined
      ? getRequestContext()?.userId
      : asId(fields.actor);
  const targetId = asId(
    fields.target,
    fields.targetIsTeam ? isTeamId : isPipesHubId,
  );
  const org = asId(fields.org);
  const groupId = asId(fields.group);
  const teamId = asId(fields.team, isTeamId);
  const keyId = asId(fields.key);
  const invalidId = [actorId, targetId, org, groupId, teamId, keyId].includes(
    null,
  );
  const reason = invalidId
    ? 'invalid_id'
    : fields.reason === undefined
      ? null
      : SNAKE_TOKEN.test(fields.reason)
        ? fields.reason
        : 'other';
  // The logger fills a missing request org from org_id, shown as the provider decides.
  const name = EVENT_NAME.test(event) ? event : INVALID_EVENT;
  Logger.getInstance({ service: 'audit' }).info(name, {
    ...(typeof org === 'string' && { org_id: org }),
    actor: shownUser(actorId),
    target: fields.targetIsUser ? shownUser(targetId) : (targetId ?? null),
    ...(typeof groupId === 'string' && { group_id: groupId }),
    ...(typeof teamId === 'string' && { team_id: teamId }),
    ...(typeof keyId === 'string' && { key_id: keyId }),
    ...(fields.scopes !== undefined && { scopes: shownScopes(fields.scopes) }),
    ...(fields.version !== undefined && { version: fields.version }),
    ...(fields.origin !== undefined && {
      origin: SNAKE_TOKEN.test(fields.origin) ? fields.origin : 'other',
    }),
    ...(fields.count !== undefined && { count: fields.count }),
    outcome: fields.outcome,
    reason,
    // The request body names the method, so only a known one is ever printed.
    ...(fields.authMethod !== undefined && {
      auth_method: AUTH_METHODS.has(fields.authMethod)
        ? fields.authMethod
        : 'other',
    }),
    event_name: name,
  });
}

/**
 * Tag a refusal with why it was refused (a snake_case code), on a symbol key:
 * never in a response body, a spread, JSON or a log line. The first tag wins.
 * The handler that ends the request audits it once (auditRefusal).
 */
export function refusal<E extends Error>(error: E, reason: string): E {
  if (!(REFUSAL in error)) {
    Object.defineProperty(error, REFUSAL, {
      value: reason,
      enumerable: false,
    });
  }
  return error;
}

/** The reason this error was refused for. Its cause is not read: a system error wrapping a refusal is not a refusal. */
export function refusalReason(error: unknown): string | undefined {
  if (!(error instanceof Error) || !(REFUSAL in error)) return undefined;
  return (error as unknown as Record<symbol, string>)[REFUSAL];
}

/**
 * One failure line for `event` when `error` is a refusal it may carry. Any other
 * error (a system failure, or a refusal that belongs to another event) writes
 * nothing here; the error middleware logs it.
 */
export function auditRefusal(
  event: string,
  error: unknown,
  who: Pick<
    AuditFields,
    | 'actor'
    | 'org'
    | 'authMethod'
    | 'target'
    | 'targetIsUser'
    | 'targetIsTeam'
    | 'key'
  >,
  allowed: readonly string[],
): void {
  const reason = refusalReason(error);
  if (reason === undefined || !allowed.includes(reason)) return;
  audit(event, { ...who, outcome: 'failure', reason });
}
