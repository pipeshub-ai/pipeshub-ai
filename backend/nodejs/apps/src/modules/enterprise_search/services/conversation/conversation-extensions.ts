import { shownTitle } from '../../../../libs/utils/quoted-selection';
import { Request, RequestHandler, Router } from 'express';
import { Container } from 'inversify';
import { ownersFailures } from '../../../../libs/repositories/conversation/chat-files';
import type { SessionRoleLookup } from '../../../agent-harness/ports/session-roles';
import { z, ZodRawShape } from 'zod';
import { AuthenticatedUserRequest } from '../../../../libs/middlewares/types';
import { Logger } from '../../../../libs/services/logger.service';
import type { KeyValueStoreService } from '../../../../libs/services/keyValueStore.service';
import { CallerIdentity } from '../../../../libs/types/caller-identity';
import { IUserDirectory } from '../../../user_management/services/user-directory.service';
import { AppConfig } from '../../../tokens_manager/config/config';
import { TurnSession, IMessagePart } from '../../types/conversation.interfaces';
import { sanitizeAnswerMessage } from '../../utils/answer-sanitizer';
import type { DefaultChatModel } from '../../utils/default-chat-model';
import { AccessView } from './domain/types';
import {
  ConversationAccessGrant,
  ConversationRequestContext,
} from './http/conversation-context';
import {
  IChatContentAccess,
  RecordPermissionChatContentAccess,
} from './sharing/chat-content-access';
import { IConversationSharing } from './sharing/conversation-sharing';
import { TurnExtension } from './turn/turn-extension';
import { ProjectUpdateExtension } from '../../../projects/services/project.service';
import type { IProject } from '../../../projects/types/project.interfaces';
import { defaultTurnExtension } from './turn/default-turn-extension';
import { schemaExtensions } from '../../../../edition-schemas';
import { defaultListSelect } from '../../schema/schema-extensions';
import type { EditionSessionUpdate } from '../../../../libs/repositories/conversation';
import type { Tx } from '../../../../libs/repositories/uow';
import { tellSharedUsersOnceDeleted } from './sharing/shared-chat-notices';

/** What the AI backend is told about one earlier tool call. */
export interface PreviousToolResult {
  tool_id?: string;
  tool_name?: string;
  args?: Record<string, unknown>;
  result: string;
  result_summary?: string;
  status: 'success' | 'error';
  artifact_id?: string;
}

/** How stored conversations are shown. */
export interface ConversationViewExtension {
  /**
   * The title a list row or detail shows for a stored title; with the conversation and who reads it, as that reader
   * may see it (none: the reader's app shows its untitled name).
   */
  displayTitle(
    title: string | undefined,
    conversation?: object,
    viewerId?: string,
  ): string | undefined;
  /**
   * One stored message as `viewerId` may see it; left out, as anyone may. `ownerId` is its conversation's owner, whose
   * turn a row that names no sender is.
   */
  viewMessage<T extends object>(
    message: T,
    viewerId?: string,
    ownerId?: string,
  ): T;
  /** Whether a tool the edition adds brings a run nothing but what every reader of its chat sees. Left out, none does. */
  readsNothing?(tool: string): boolean;
  /** A stored conversation, without its messages, as `viewerId` may see it; left out, as anyone may. */
  viewConversation<T extends object>(conversation: T, viewerId?: string): T;
  /**
   * Its copy of why runs failed (`failReason`, `conversationErrors`, `failedRunBy`) as `viewerId` may see it; left out,
   * the owner's alone (`ownersRunFailures`).
   */
  viewRunFailures<T extends object>(conversation: T, viewerId?: string): T;
  /**
   * Rows on their way to `reader`, with the sources other people's messages name (in their filters and their text)
   * as the reader may see them. `ownerOf` gives the owner of a row's chat, whose rows with no author they are;
   * `stored` the rows as stored, for rows a check on the way has changed. Left out, as stored.
   */
  viewSources<T extends object>(
    rows: T[],
    reader: { orgId: string; userId: string },
    ownerOf: (row: T) => string,
    stored?: readonly object[],
  ): Promise<T[]>;
  /**
   * Whether the caller of a write that targets a stored row sees that row well enough to act on it; when not, the
   * write answers as for a row that is not there. Left out, yes.
   */
  rowShownTo(req: AuthenticatedUserRequest, row: object): Promise<boolean>;
  /**
   * Another user's row (`row`, as stored) as a viewer may see it once its record references are checked and its
   * reasoning, tool steps and results are left out (`view`): what else of it the viewer is kept from. It gives back
   * nothing `view` left out; any reasoning, tool steps or results it does give back are cut again. Left out, `view` as
   * it is.
   */
  viewOthersRow<T extends object>(view: T, row: object): T;
  /**
   * What the run of each of `rows` read, as it is stored (`sourcesRead`), one for one: undefined for a row that says
   * nothing of it. For the check of a reader alone, never part of a view. Left out, what the rows carry.
   */
  runReads(rows: readonly object[], orgId: string): Promise<unknown[]>;
  /** The words of a message someone added to their run, as another reader is given them. Left out, as written. */
  addedText(text: string): string;
  /**
   * What the runs of these messages read (`sourcesRead`), by message id, for a store whose rows come without it. Asked
   * for the asker's own rows that keep answers an ended run gave; a failure fails the check. Left out, as on the row.
   */
  readsOfRows?(
    orgId: string,
    messageIds: string[],
  ): Promise<ReadonlyMap<string, unknown>>;
  /**
   * A row as an answer to `viewerId` carries it, once every check that needs its writer is made: whether it names who
   * wrote or asked for it (`authorUserId`, `requestedBy`). Left out, only to that person; who sent a collaborator's
   * turn (`senderId`) stays, which the page shows.
   */
  viewWriter<T extends object>(row: T, viewerId: string): T;
}

/** What a conversation list adds to, or takes from, its rows. */
export interface ConversationListExtension {
  /** The `select` of list queries. */
  select(ctx: ConversationRequestContext): string;
  /** The caller's access per row id, for rows the policy describes. */
  accessViews(
    ctx: ConversationRequestContext,
    rows: readonly object[],
  ): Promise<Map<string, AccessView>>;
  /** Applied to every processed row of one list page. */
  rowDecorator(
    ctx: ConversationRequestContext,
    rows: readonly object[],
  ): Promise<<T extends object>(row: T) => T>;
  /** A row as a caller who does not own it may see it. */
  redactRecipients<T extends object>(
    ctx: ConversationRequestContext,
    row: T,
  ): T;
  /**
   * The state clause of an archive list when the policy archives per member (document-store terms); undefined: the
   * conversation-wide archive.
   */
  archivedStateFilter(
    ctx: ConversationRequestContext,
  ): Record<string, unknown> | undefined;
  /** The clause archive lists that build their own owner filter add, if any. */
  ownArchivedClause(
    ctx: ConversationRequestContext,
  ): Record<string, unknown> | undefined;
}

export interface ArchiveDecision {
  archived: boolean;
  /** The update to apply instead of the conversation-wide archive flag, when there is one. */
  update?: EditionSessionUpdate;
}

/** Archive and unarchive of one conversation. */
export interface ConversationArchiveExtension {
  /** Fields the archive routes load beyond the defaults. */
  readonly projection: string | undefined;
  /**
   * The stored fields an archive list or archive search row carries, by name: no other field of a chat reaches one.
   * Undefined keeps the default edition's rows: every field but those the schema never selects and the edition's own.
   */
  rowFields(ctx: ConversationRequestContext): readonly string[] | undefined;
  decide(
    ctx: ConversationRequestContext,
    session: TurnSession,
    userId: string,
    action: 'archive' | 'unarchive',
  ): ArchiveDecision;
}

/**
 * Pins of the people a conversation is shared with. Its creator's pin is the conversation's own `isPinned`;
 * anyone else's, where an extension allows it, is kept by the extension and counts in their own list only.
 */
export interface ConversationPinExtension {
  /** Pins or unpins it in the caller's own list; false when the caller can't pin it this way. */
  setOwn(
    ctx: ConversationRequestContext,
    grant: ConversationAccessGrant,
    pinned: boolean,
  ): Promise<boolean>;
  /** The conversations the caller pinned through `setOwn`; undefined when there are no such pins. */
  ownIds(
    ctx: ConversationRequestContext,
  ): Promise<Array<{ toString(): string }> | undefined>;
}

/** What a conversation detail adds to its messages. */
export interface ConversationDetailExtension {
  decorate<R extends { messages: object[] }>(
    req: AuthenticatedUserRequest,
    response: R,
    rows: readonly object[],
    context: { users: IUserDirectory; ownerId: string },
  ): Promise<R>;
  /**
   * The detail's rows as the reader check shows them (`shown`), beside the same rows as they were handed to it
   * (`before`, in the same order): an extension gives back what the check's per-record view cleared and the reader may
   * read. The default keeps `shown`. `detail`: what they go out in, with the rows as `stored`; an extension may set its
   * `rev` back, so that the client's next read of changes brings a row the check could not settle once more.
   */
  afterReaderCheck<M extends object>(
    before: readonly M[],
    shown: M[],
    detail?: {
      req: AuthenticatedUserRequest;
      response: { rev?: number };
      stored: readonly object[];
    },
  ): M[];
  /**
   * More conditions on the detail's rows, for its count and pages: rows the caller is given none of are left out of
   * both, so its pages and totals are what the caller reads. Left out, none.
   */
  rowFilter?(
    req: AuthenticatedUserRequest,
    sessionId: string,
  ): Promise<Record<string, unknown>>;
}

/** How earlier turns are retold to the AI backend. */
export interface HistoryExtension {
  /** Replaces what the AI backend is told about one earlier tool call; undefined keeps the default. */
  toolResult(part: IMessagePart): PreviousToolResult | undefined;
}

/** A fork that committed: the chat forked, the new chat, and what the new chat took from it. */
export interface ConversationForkEvent {
  orgId: string;
  /** Who forked; the new chat is theirs. */
  userId: string;
  /** The chat forked. */
  sourceId: string;
  /** The message the fork was cut at. */
  messageId: string;
  /** The new chat. */
  forkId: string;
  /** How many rows the new chat holds. */
  messages: number;
  /** How many files were copied into it. */
  artifacts: number;
}

/** A project delete that committed, with the chats it deleted. */
export interface ProjectChatsDeletedEvent {
  orgId: string;
  projectId: string;
  /** The project's name when it was deleted. */
  projectName: string;
  /** Who deleted it. */
  deletedBy: string;
  /**
   * The chats the delete itself took (none deleted before it, none moved out of the project before it); never empty.
   * On MongoDB without a transaction, two deletes of the same project by the same user in the same millisecond that each
   * take some chats can both report the chats of both, so a consumer must be idempotent per chat id.
   */
  chatIds: readonly string[];
  /**
   * Who could open the project just before the delete, as `ProjectService.computeRole` reads it: its owner, its members
   * and its visibility. Nobody can open it once it is deleted, so this is the only record of that.
   */
  access: Pick<IProject, 'userId' | 'members' | 'visibility'>;
}

/** Things that happened to a conversation, for an extension that reacts to them. */
export interface ConversationEventsExtension {
  /** Fire and forget; never throws. */
  turnCompleted(event: {
    orgId: string;
    sessionId: string;
    senderUserId: string;
  }): Promise<void>;
  /** Inside the delete's unit of work: a failure aborts it. */
  conversationDeleted(
    req: AuthenticatedUserRequest,
    grant: ConversationAccessGrant,
    tx?: Tx,
  ): Promise<void>;
  /** After a person renamed it, with the title they typed; the rename is saved whether this fails or not. */
  conversationRenamed(req: AuthenticatedUserRequest): Promise<void>;
  /** After the fork commits; the caller does not wait on it. Fire and forget; never throws. */
  conversationForked(
    req: AuthenticatedUserRequest,
    fork: ConversationForkEvent,
  ): Promise<void>;
  /**
   * After a project delete commits, once, with the chats it deleted; not when the delete fails, finds the project
   * already deleted, or took no chat. The delete stands whether this fails or not. In the rare case `chatIds` describes,
   * two calls can carry overlapping ids: handle each chat id idempotently.
   */
  chatsDeletedWithProject(event: ProjectChatsDeletedEvent): Promise<void>;
}

/** A chat's project and whether it is visible to that project's members, as stored. */
export interface ProjectPlacement {
  projectId?: string;
  visibility?: 'private' | 'project';
}

/** What a change of a chat's project placement also stores: fields to set, and fields to unset. */
export interface ProjectPlacementFields {
  set: Record<string, unknown>;
  unset: string[];
}

/** Writes that change who may read a conversation or a project's conversations. */
export interface ConversationAclExtension {
  /** Update fields every such write carries. */
  versionBump(): Record<string, unknown>;
  /** The same change, on a document about to be saved. */
  bumpDocument(doc: object): void;
  /** What a chat created at, or moved from `before` to, `after` also stores; the caller merges it into its write. */
  projectPlacement(
    before: ProjectPlacement,
    after: ProjectPlacement,
    now: Date,
  ): ProjectPlacementFields;
  /**
   * Takes an agent chat out of its project for the start-up move-out, as an unlink (`projectId: null`) does: the project
   * link and placement fields cleared, its `rev` and access version moved, only while it is still a live agent chat in
   * `projectId`. True when it wrote. Without it the move-out writes `versionBump` and `projectPlacement` as
   * document-store updates (`moveAgentSessionOutOfProject`).
   */
  moveAgentChatOutOfProject?(session: {
    orgId: string;
    id: string;
    projectId: string;
    projectVisibility?: 'private' | 'project';
  }): Promise<boolean>;
}

/** What a project update needs besides the shared settings. */
export interface ProjectSettingsExtension {
  /** The `PATCH /projects/:projectId` request schema, when the extension accepts more fields. */
  readonly updateSchema?: z.ZodObject;
  /** Reads the extension's fields from a validated request; undefined when there are none. */
  forUpdate(
    req: AuthenticatedUserRequest,
  ): Promise<ProjectUpdateExtension | undefined>;
}

export interface ProjectExtension {
  /** Undefined: project updates have only the shared settings. */
  settings(container: Container): ProjectSettingsExtension | undefined;
}

/** Users and teams leaving the org. */
export interface PrincipalLifecycleExtension {
  /** Before the user is marked deleted, so a failure leaves the delete retryable. Returns fields for the delete response. */
  userDeleted(
    orgId: string,
    userId: string,
    context: { actorUserId: string; requestId?: string; logger: Logger },
  ): Promise<Record<string, unknown>>;
  /** After the team is deleted upstream. */
  teamDeleted(orgId: string, teamId: string): Promise<void>;
}

export interface AgentExtension {
  /** An agent was created, changed or removed: drop anything cached about it. */
  changed(identity: CallerIdentity, agentKey: string | undefined): void;
  /**
   * Before an agent is deleted, while it can still say who may use it: gets ready to keep some of its chats. Resolves to
   * what the delete calls once the agent is gone, which returns the ids of the agent's chats to keep; every other chat of
   * the agent is deleted with it. When the delete fails, that is never called. When `deleting` rejects, or what it
   * resolved to rejects, nothing is kept: every chat of the agent is deleted with it, as before any build kept one.
   */
  deleting(
    identity: CallerIdentity,
    agentKey: string,
  ): Promise<() => Promise<readonly string[]>>;
  /** The ids of a deleted agent's chats that `deleting` kept, which the agent's purge keeps too. */
  keptChats(orgId: string, agentKey: string): Promise<readonly string[]>;
}

/** What the chat and agent routers mount besides their own routes. */
export interface ConversationRouteExtension {
  /** Routes mounted before the router's own (so `/:conversationId` does not shadow them). */
  mountFirst(
    router: Router,
    container: Container,
    kind: 'chat' | 'agent',
  ): void;
  /** Routes mounted after the router's own. */
  mountLast(router: Router, container: Container, kind: 'chat' | 'agent'): void;
  /** Middleware of the routes that start a conversation, before the guard. */
  firstSend(container: Container): RequestHandler[];
  /** Middleware of `/share` and `/unshare`, after the authorize guard. */
  share(container: Container): RequestHandler[];
  /** The write behind `/share` and `/unshare`; undefined, the default read-only sharing. */
  sharing(container: Container): IConversationSharing | undefined;
  /** Request body fields a route accepts besides its own. */
  requestFields(
    kind: 'firstSend' | 'followUp' | 'agentCreate' | 'agentUpdate',
  ): ZodRawShape;
  /** Routes of the notification router mounted before its own. */
  mountNotificationRoutes(router: Router, container: Container): void;
  /** Replaces the agent create handler; undefined keeps the default. */
  createAgent(
    container: Container,
    appConfig: AppConfig,
  ): RequestHandler | undefined;
  /**
   * The participants' roles the turn routes' role guards read, when the build's access is more than the
   * conversation's direct shares (a team's role, say); undefined (the default) reads the stored shares.
   */
  sessionRoles(container: Container): SessionRoleLookup | undefined;
  /**
   * Reads the org's AI model settings for the chat and agent sends, when the build reads them other than
   * from the org's own stored key; undefined (the default) reads the stored key.
   */
  aiModelsReader(): AiModelsReader | undefined;
  /**
   * For a build with its own models reader: the model to record on a chat whose named model is not in `llms`, given the
   * one the list says stands in for it; null keeps the name as sent. Left out, every such name is kept.
   */
  standInModel?(
    keyValueStoreService: Pick<KeyValueStoreService, 'get'>,
    req: Request,
    standIn: DefaultChatModel,
    llms: readonly unknown[],
  ): Promise<DefaultChatModel | null>;
}

/** `orgId` is the caller's org from `req.user`, for a request that reached the route with no org bound. */
export type AiModelsReader = (
  keyValueStoreService: Pick<KeyValueStoreService, 'get'>,
  orgId?: string,
) => Promise<{ readonly llm?: unknown } | null>;

/**
 * The conversation module's extension points, one object per area. The defaults are the
 * single-owner behaviour; `useConversationExtensions` replaces whole areas at startup.
 */
export interface ConversationExtensions {
  turns: TurnExtension;
  views: ConversationViewExtension;
  lists: ConversationListExtension;
  archives: ConversationArchiveExtension;
  pins: ConversationPinExtension;
  details: ConversationDetailExtension;
  history: HistoryExtension;
  events: ConversationEventsExtension;
  acl: ConversationAclExtension;
  content: IChatContentAccess;
  agents: AgentExtension;
  routes: ConversationRouteExtension;
  projects: ProjectExtension;
  lifecycle: PrincipalLifecycleExtension;
}

/** An id as stored (a string, or an ObjectId) as text; undefined when there is none. */
const idText = (value: unknown): string | undefined => {
  if (typeof value === 'string') return value === '' ? undefined : value;
  if (value === null || typeof value !== 'object') return undefined;
  const text = (value as { toString(): string }).toString();
  return text === '' || text === '[object Object]' ? undefined : text;
};

/** `row` without those of `fields` that name someone other than `viewerId`. */
const withoutPeople = <T extends object>(
  row: T,
  fields: readonly string[],
  viewerId: string,
): T => {
  const others = fields.filter((field) => {
    const id = idText((row as Record<string, unknown>)[field]);
    return id !== undefined && id !== viewerId;
  });
  if (others.length === 0) return row;
  return Object.fromEntries(
    Object.entries(row).filter(([field]) => !others.includes(field)),
  ) as T;
};

/**
 * A chat's own copy of why its runs failed, as one viewer may see it. Only the owner's own runs copy their reason onto
 * the chat (`failReason`, `conversationErrors`: `failsOnConversation`, and the harness's writer alike), so those go to
 * the owner alone, and only what names them (`ownersFailures`); whose run failed (`failedRunBy`) goes to that person
 * alone. Anyone else reads a failed run as its error row tells them, which says only that it failed. With no viewer
 * named, as stored.
 */
export const ownersRunFailures = <T extends object>(
  conversation: T,
  viewerId?: string,
): T => {
  if (viewerId === undefined) return conversation;
  const fields = conversation as T & {
    initiator?: unknown;
    userId?: unknown;
    failReason?: unknown;
    conversationErrors?: unknown;
    failedRunBy?: unknown;
  };
  // The owner as the writes tell it (`isOwnersTurn`).
  const owner = idText(fields.userId) ?? idText(fields.initiator);
  const ownsChat = owner !== undefined && owner === viewerId;
  const ranIt = idText(fields.failedRunBy) === viewerId;
  const hidesAsker = !ranIt && 'failedRunBy' in fields;
  const saysWhy = 'failReason' in fields || 'conversationErrors' in fields;
  if (!hidesAsker && !saysWhy) return conversation;
  const errors = fields.conversationErrors;
  const theirs = ownersFailures(
    ownsChat ? viewerId : undefined,
    Array.isArray(errors) ? (errors as object[]) : [],
    fields.failReason,
  );
  // A copy without the others', the rest in the order it has.
  const shown: Record<string, unknown> = { ...fields };
  if (theirs.failReason === undefined) delete shown['failReason'];
  if (!ownsChat) delete shown['conversationErrors'];
  else if (Array.isArray(errors)) shown['conversationErrors'] = theirs.errors;
  if (hidesAsker) delete shown['failedRunBy'];
  return shown as T;
};

/** Who a chat is shared with, and at what level, is its owner's to see: anyone else's row carries no `sharedWith`. */
export const ownersRecipients = <T extends object>(
  row: T,
  viewerId: string,
): T => {
  const fields = row as T & {
    initiator?: unknown;
    userId?: unknown;
    sharedWith?: unknown;
  };
  const owner = idText(fields.userId) ?? idText(fields.initiator);
  if (owner === viewerId || !('sharedWith' in fields)) return row;
  const shown: Record<string, unknown> = { ...fields };
  delete shown['sharedWith'];
  return shown as T;
};

const defaults = (): ConversationExtensions => ({
  turns: defaultTurnExtension,
  views: {
    displayTitle: (title) => title,
    viewMessage: (message) => message,
    viewConversation: (conversation) => conversation,
    viewRunFailures: (conversation, viewerId) =>
      ownersRunFailures(conversation, viewerId),
    viewSources: (rows) => Promise.resolve(rows),
    rowShownTo: () => Promise.resolve(true),
    viewOthersRow: (view) => view,
    viewWriter: (row, viewerId) =>
      withoutPeople(row, ['authorUserId', 'requestedBy'], viewerId),
    runReads: (rows) =>
      Promise.resolve(
        rows.map((row) => (row as { sourcesRead?: unknown }).sourcesRead),
      ),
    addedText: (text) => text,
  },
  lists: {
    select: () => defaultListSelect(schemaExtensions),
    accessViews: () => Promise.resolve(new Map()),
    rowDecorator: () => Promise.resolve((row) => row),
    redactRecipients: (ctx, row) => ownersRecipients(row, ctx.caller.userId),
    archivedStateFilter: () => undefined,
    ownArchivedClause: () => undefined,
  },
  archives: {
    projection: undefined,
    rowFields: () => undefined,
    decide: (_ctx, session) => ({ archived: session.isArchived === true }),
  },
  pins: {
    setOwn: () => Promise.resolve(false),
    ownIds: () => Promise.resolve(undefined),
  },
  details: {
    decorate: (_req, response) => Promise.resolve(response),
    afterReaderCheck: (_before, shown) => shown,
    rowFilter: () => Promise.resolve({}),
  },
  history: { toolResult: () => undefined },
  events: {
    turnCompleted: () => Promise.resolve(),
    conversationDeleted: (req, grant) => {
      tellSharedUsersOnceDeleted(req, grant.session);
      return Promise.resolve();
    },
    conversationRenamed: () => Promise.resolve(),
    conversationForked: () => Promise.resolve(),
    chatsDeletedWithProject: () => Promise.resolve(),
  },
  acl: {
    versionBump: () => ({}),
    bumpDocument: () => undefined,
    projectPlacement: () => ({ set: {}, unset: [] }),
  },
  content: new RecordPermissionChatContentAccess(),
  agents: {
    changed: () => undefined,
    deleting: () => Promise.resolve(() => Promise.resolve([])),
    keptChats: () => Promise.resolve([]),
  },
  routes: {
    mountFirst: () => undefined,
    mountLast: () => undefined,
    firstSend: () => [],
    share: () => [],
    sharing: () => undefined,
    requestFields: () => ({}),
    mountNotificationRoutes: () => undefined,
    createAgent: () => undefined,
    sessionRoles: () => undefined,
    aiModelsReader: () => undefined,
  },
  projects: { settings: () => undefined },
  lifecycle: {
    userDeleted: () => Promise.resolve({}),
    teamDeleted: () => Promise.resolve(),
  },
});

let current: ConversationExtensions | undefined;

/** `next` in place of the defaults, whose titles are shown by the one rule (`shownTitle`). */
const extended = (
  next: Partial<ConversationExtensions> = {},
): ConversationExtensions => {
  const all = { ...defaults(), ...next };
  const { views } = all;
  return {
    ...all,
    views: {
      ...views,
      displayTitle: (title, conversation, viewerId) =>
        views.displayTitle(shownTitle(title), conversation, viewerId),
    },
  };
};

export function conversationExtensions(): ConversationExtensions {
  current ??= extended();
  return current;
}

/**
 * Whether the stream relay forwards a custom AI-backend event the shared list does not name: one the turn extension
 * stores as a card, or one its client acts on.
 */
export function extensionRelays(eventName: string): boolean {
  const { turns } = conversationExtensions();
  return (
    turns.toolCardFor(eventName) !== undefined ||
    turns.relayedCustomEvents.has(eventName)
  );
}

/** Replaces the given areas; `undefined` restores every default. */
export function useConversationExtensions(
  next: Partial<ConversationExtensions> | undefined,
): void {
  current = extended(next);
}

/** For a message list. */
export const viewMessages = <T extends object>(
  messages: readonly T[],
  viewerId?: string,
  ownerId?: string,
): T[] =>
  messages.map((m) =>
    sanitizeAnswerMessage(
      conversationExtensions().views.viewMessage(m, viewerId, ownerId),
    ),
  );

/** An answer's rows, each naming its writer to `viewerId` only as the edition lets it (`viewWriter`). */
export const viewWriters = <T extends object>(
  rows: readonly T[],
  viewerId: string,
): T[] =>
  rows.map((row) => conversationExtensions().views.viewWriter(row, viewerId));
