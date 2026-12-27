import { InternalServerError } from '../../../../../libs/errors/http.errors';
import { AuthenticatedUserRequest } from '../../../../../libs/middlewares/types';
import { AccessPath } from '../../../../authz/domain/types';
import type { ProjectDto } from '../../../../projects/types/project.interfaces';
import { toPlain } from '../../../../../libs/repositories/plain';
import type {
  EditionSessionFilter,
  ListAccess,
  ListScope,
} from '../../../../../libs/repositories/conversation';
import { AccessView, Caller, GrantedRole } from '../domain/types';
import { ScopedSession } from '../scoped-session';
import { LeaseHandle, LeaseLostError } from '../turn/run-lease';

export interface ConversationAccessGrant {
  readonly session: ScopedSession;
  readonly role: GrantedRole;
  readonly via: readonly AccessPath[];
  readonly caller: Caller;
  /** Set by guards whose policy describes the caller's access in responses. */
  readonly view?: AccessView;
}

export interface ConversationRequestContext {
  /** Per-conversation routes. */
  readonly grant?: ConversationAccessGrant;
  readonly caller: Caller;
  /** List routes under the default policy: who the list shows chats to. */
  readonly listAccess?: ListAccess;
  /** List routes with `sharedWithMeList`, under the default policy: the shared-with-me list's. */
  readonly sharedListAccess?: ListAccess;
  /**
   * List routes under a policy of its own (an edition's): its condition in the document store's terms, always
   * `{ $and: [clause] }`, applied in place of `listAccess`. MongoDB only.
   */
  readonly listFilter?: EditionSessionFilter;
  /** As `listFilter`, for the shared-with-me list: chats shared to the caller directly or through a team. */
  readonly sharedListFilter?: EditionSessionFilter;
  /** List routes: projects whose shared chats the caller can see. */
  readonly accessibleProjectIds?: readonly string[];
  /**
   * Set by guards whose access policy adds turn preconditions and run leases: the turn handlers
   * then run those checks before the first stream byte. Absent with the default guards.
   */
  readonly extended?: boolean;
  /** The conversation's project, loaded by `runLease()` when the conversation has one. */
  readonly project?: ProjectDto;
  /**
   * Set by a guard that authorized a conversation of another kind than the route's own; the
   * handlers that read their conversation by kind then read that kind instead.
   */
  readonly kindFilter?: EditionSessionFilter;
  /**
   * Set by a guard whose conversation's rows are read as another chat than the grant's session says (a thread's, read
   * as a part of its room: the room's owner and people, under the thread's own id).
   */
  readonly readSession?: ScopedSession;
  /**
   * Set by `runLease()` under an extended policy: acquired, not heartbeating. The turn handler takes it with
   * `claimLease(req)`, starts the heartbeat, and settles it through `TurnLifecycle`. A lease nobody
   * claims is released when the response closes.
   */
  readonly lease?: LeaseHandle;
}

type LeaseState = 'held' | 'claimed' | 'released';
const leaseStates = new WeakMap<LeaseHandle, LeaseState>();

const contexts = new WeakMap<object, ConversationRequestContext>();

/** Throws when no guard ran, so a route that forgot its guard fails closed. */
export function conversationContextOf(
  req: AuthenticatedUserRequest,
): ConversationRequestContext {
  const ctx = contexts.get(req);
  if (!ctx) {
    throw new InternalServerError('conversation guard not mounted');
  }
  return ctx;
}

/** The project the guard checked, as an AI request takes it (string ids); undefined when it checked none. */
export const guardedProjectOf = (
  req: AuthenticatedUserRequest,
): ProjectDto | undefined => {
  const { project } = conversationContextOf(req);
  return project ? toPlain<ProjectDto>(project) : undefined;
};

/** Whether the guard applied an extended policy; false when no guard ran, which keeps a handler mounted without one on the default path. */
export function extendedTurnFor(req: object): boolean {
  return contexts.get(req)?.extended === true;
}

/** The kind filter a handler reads its conversation with: the guard's when it set one, else the handler's own. */
export function kindFilterOf(
  req: object,
  own: EditionSessionFilter,
): EditionSessionFilter {
  return contexts.get(req)?.kindFilter ?? own;
}

export function setConversationContext(
  req: AuthenticatedUserRequest,
  ctx: ConversationRequestContext,
): void {
  contexts.set(req, ctx);
}

/** Who the guarded list shows chats to: the default policy's rule, or the policy's own condition. */
export function listScopeOf(req: AuthenticatedUserRequest): ListScope {
  const { listAccess, listFilter } = conversationContextOf(req);
  if (listFilter) return { editionFilter: listFilter };
  if (listAccess) return { access: listAccess };
  throw new InternalServerError('list guard not mounted');
}

/** For per-conversation handlers; a list or `caller()` route has no grant and fails closed. */
export function conversationGrantOf(
  req: AuthenticatedUserRequest,
): ConversationAccessGrant {
  const { grant } = conversationContextOf(req);
  if (!grant) {
    throw new InternalServerError('conversation guard not mounted');
  }
  return grant;
}

/** As `listScopeOf`, for the shared-with-me list. */
export function sharedListScopeOf(req: AuthenticatedUserRequest): ListScope {
  const { sharedListAccess, sharedListFilter } = conversationContextOf(req);
  if (sharedListFilter) return { editionFilter: sharedListFilter };
  if (sharedListAccess) return { access: sharedListAccess };
  throw new InternalServerError('shared list guard not mounted');
}

/**
 * The guard's own kind condition when it set one (`kindFilter`), merged over `extra`, for the store to apply in place of
 * the route's kind; undefined under the default policy.
 */
export function editionKindOf(
  req: object,
  extra: EditionSessionFilter = {},
): EditionSessionFilter | undefined {
  const kind = contexts.get(req)?.kindFilter;
  return kind ? { ...extra, ...kind } : undefined;
}

/** The chat a guarded request's rows are read as, for the reader check; undefined when no guard granted one. */
export function readSessionOf(req: object): ScopedSession | undefined {
  const ctx = contexts.get(req);
  return ctx?.readSession ?? ctx?.grant?.session;
}

/** The grant's access view under an extended policy; undefined otherwise, so responses keep their default shape. */
export function accessViewOf(
  req: AuthenticatedUserRequest,
): AccessView | undefined {
  const ctx = conversationContextOf(req);
  return ctx.extended === true ? ctx.grant?.view : undefined;
}

/** Marks the lease as `held` until a handler claims it. */
export function trackLease(lease: LeaseHandle): void {
  leaseStates.set(lease, 'held');
}

/**
 * The turn handler takes ownership of the context's lease and becomes responsible for settling it.
 * Throws `LeaseLostError` when the response already closed and the lease was released unclaimed.
 */
export function claimLease(req: AuthenticatedUserRequest): LeaseHandle {
  const { lease } = conversationContextOf(req);
  if (!lease) {
    throw new InternalServerError('run lease not acquired');
  }
  if (leaseStates.get(lease) === 'released') {
    throw new LeaseLostError(lease.runId);
  }
  leaseStates.set(lease, 'claimed');
  return lease;
}

/** True when the lease was still unclaimed, which makes the caller responsible for releasing it. */
export function takeUnclaimedLease(lease: LeaseHandle): boolean {
  if (leaseStates.get(lease) !== 'held') {
    return false;
  }
  leaseStates.set(lease, 'released');
  return true;
}
