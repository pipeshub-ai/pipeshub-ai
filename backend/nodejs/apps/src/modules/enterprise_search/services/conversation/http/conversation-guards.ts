import { RequestHandler } from 'express';
import { AuthenticatedUserRequest } from '../../../../../libs/middlewares/types';
import { ConversationOperation, ConversationRef } from '../domain/types';

export type GuardKind = ConversationRef['kind'];
/** `'any'` is a list over both kinds. */
export type ListKind = GuardKind | 'any';

export type GuardMarkValue =
  | { readonly op: ConversationOperation; readonly kind: GuardKind }
  | { readonly lease: true; readonly kind: GuardKind }
  | { readonly list: true; readonly kind: ListKind }
  | { readonly caller: true };

/** Lets the route-table test read what a layer guards from `router.stack`. */
export const GUARD_MARK = Symbol.for('conversation.guard');

export function guardMarkOf(handler: unknown): GuardMarkValue | undefined {
  return (handler as { [GUARD_MARK]?: GuardMarkValue })[GUARD_MARK];
}

export const markGuard = <T extends RequestHandler>(
  handler: T,
  value: GuardMarkValue,
): T => Object.defineProperty(handler, GUARD_MARK, { value });

/** `extended` is whether the guard's policy is extended, for surfaces whose default output must not change. */
export type PerRequest =
  boolean | ((req: AuthenticatedUserRequest, extended: boolean) => boolean);

/** `'exclude'` hides what the caller archived for themself; `'only'` lists it. */
export type ArchiveScope = 'exclude' | 'only';

export interface ListScopeOptions {
  includeOwned?: PerRequest;
  includeShared?: PerRequest;
  /** Whether chats shared to the caller's projects are listed. */
  includeProjects?: PerRequest;
  /** `'never'` lists owned and project chats only. */
  shareRows?: 'always' | 'never';
  /** Per-user archive scope; the default policy archives conversation-wide (`isArchived`) and ignores it. */
  archived?: ArchiveScope;
  /** Also builds `sharedListFilter`: chats shared to the caller by `sharedWith` rows only. */
  sharedWithMeList?: boolean;
}

export const resolveOption = (
  option: PerRequest | undefined,
  req: AuthenticatedUserRequest,
  extended: boolean,
): boolean =>
  option === undefined
    ? true
    : typeof option === 'boolean'
      ? option
      : option(req, extended);

export type LeaseOperation = Extract<
  ConversationOperation,
  'send' | 'regenerate'
>;

export interface RunLeaseOptions {
  /** `regenerate` adds no message. Default `send`. */
  op?: LeaseOperation;
}

/**
 * Route middleware that authorizes a conversation request and stores a `ConversationRequestContext`
 * the handlers read. Errors go to `next(err)`, before any SSE header.
 */
export interface IConversationGuards {
  /** A per-conversation route: the caller must be allowed `op` on `:conversationId`. */
  authorize(op: ConversationOperation, kind: GuardKind): RequestHandler;
  /** Turn preconditions after `authorize('send'|'regenerate')`, before any SSE header. */
  runLease(kind: GuardKind, options?: RunLeaseOptions): RequestHandler;
  /** A list route: stores the filter of the conversations the caller may see. */
  listScope(kind: ListKind, options?: ListScopeOptions): RequestHandler;
  /** A route that creates a conversation: stores the caller. */
  caller(): RequestHandler;
  /**
   * Of `userIds`, those who may read the stored chat now, decided as its read routes decide it, for all of them in
   * one pass: what is sent about the chat with no request to authorize (a notice, a socket event) goes to these only.
   * Absent, nobody but the owner is told. `teamIds`: the teams of each person asked about, where the caller knows them;
   * a person left out reads the chat through no team.
   */
  readersAmong?(
    chat: StoredChatRef,
    userIds: readonly string[],
    teamIds?: ReadonlyMap<string, readonly string[]>,
  ): Promise<string[]>;
  /**
   * Of `userIds`, people a share of `chat` was just saved for, those the share alone admits, with nothing to read:
   * who is still told of it when `readersAmong` fails. Absent, nobody is.
   */
  admittedByShare?(
    chat: ShareAdmittedChat,
    userIds: readonly string[],
  ): readonly string[];
}

/** What of a shared chat says whether its share rows give access. */
export interface ShareAdmittedChat {
  agentKey?: unknown;
  isArchived?: unknown;
}

/** A stored chat named for a read check with no request: an agent's chat by its agent. */
export interface StoredChatRef {
  orgId: string;
  conversationId: string;
  agentKey?: string;
}
