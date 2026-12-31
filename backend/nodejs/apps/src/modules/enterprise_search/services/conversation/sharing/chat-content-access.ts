import { AIServiceCommand } from '../../../../../libs/commands/ai_service/ai.service.command';
import { HttpMethod } from '../../../../../libs/enums/http-methods.enum';
import { TokenScopes } from '../../../../../libs/enums/token-scopes.enum';
import { handleBackendError } from '../../../../../libs/errors/backend-error';
import { withCause } from '../../../../../libs/errors/base.error';
import { InternalServerError } from '../../../../../libs/errors/http.errors';
import {
  markClientSafe,
  serverFailureMessage,
} from '../../../../../libs/errors/reader-friendly';
import { getConversationRepository } from '../../../../../libs/repositories/conversation';
import { putByOf } from '../../../../../libs/repositories/conversation/chat-files';
import {
  CHAT_ATTACHMENT_CONNECTOR,
  type AttachmentsAndCitedRecords,
} from '../../../../../libs/repositories/conversation/types';
import { AuthTokenService } from '../../../../../libs/services/authtoken.service';
import { withTimeout } from '../../../../../libs/services/cache/fail-fast-cache';
import { Logger } from '../../../../../libs/services/logger.service';
import { AppConfig } from '../../../../tokens_manager/config/config';
import { AIServiceResponse } from '../../../types/conversation.interfaces';
import {
  CircuitBreaker,
  timeoutOutcome,
  type CheckOutcome,
} from '../../../utils/access-check-breaker';
import { idOf, rowAuthorOf, type ReaderRow } from '../privacy/visibility';

const logger = Logger.getInstance({ service: 'ChatContentAccess' });

const CONVERSATION_PERMISSION_SYNC_TIMEOUT_MS = 15_000;
// Awaited on a shared viewer's conversation load, so a degraded AI service must
// not stall the read.
const CONVERSATION_VIEW_PERMISSION_SYNC_TIMEOUT_MS = 3_000;

/** Of that budget, what a view waits for the store to say whose the chat's files are; the syncs get what is left. */
const CONVERSATION_VIEW_LOOKUP_TIMEOUT_MS = 1_000;

/**
 * Of that budget, what the attachments of a chat that was taken over leave for the made files asked for after them, so
 * page 1 always asks for those and the view still waits for one budget at most.
 */
const CONVERSATION_VIEW_LAST_SYNC_TIMEOUT_MS = 500;

const field = (value: unknown, key: string): unknown =>
  typeof value === 'object' && value !== null
    ? (value as Record<string, unknown>)[key]
    : undefined;

const listField = (value: unknown, key: string): readonly unknown[] => {
  const list = field(value, key);
  return Array.isArray(list) ? list : [];
};

const nonEmptyString = (value: unknown): value is string =>
  typeof value === 'string' && value !== '';

const attachedIdsOf = (message: unknown): string[] =>
  listField(message, 'attachments')
    .map((attachment) => field(attachment, 'recordId'))
    .filter(nonEmptyString);

/** The chat attachments a message's citations name. */
const citedIdsOf = (message: unknown): string[] =>
  listField(message, 'citations').flatMap((cit) => {
    const citationId = field(cit, 'citationId');
    const populated =
      field(cit, 'citationData') ??
      (field(citationId, 'metadata') ? citationId : null);
    const metadata = field(populated, 'metadata');
    const recordId = field(metadata, 'recordId');
    const connector = field(metadata, 'connector');
    return nonEmptyString(recordId) &&
      typeof connector === 'string' &&
      connector.toUpperCase() === CHAT_ATTACHMENT_CONNECTOR
      ? [recordId]
      : [];
  });

export const collectChatAttachmentRecordIds = (
  messages: readonly unknown[],
): string[] => [
  ...new Set(messages.flatMap((m) => [...attachedIdsOf(m), ...citedIdsOf(m)])),
];

/** Whether the owner sent the message, or asked for the answer; one that names nobody is the owner's. */
const isOwners = (message: unknown, ownerId: string): boolean =>
  (idOf(field(message, 'senderId')) ??
    rowAuthorOf(message as ReaderRow, ownerId)) === ownerId;

/** The files on a message the owner put there: each counts for who it is noted for, else for the message's author. */
const putThereByOwner = (message: unknown, ownerId: string): string[] => {
  const noted = new Map(
    putByOf(field(message, 'filesPutBy')).map((f) => [f.recordId, f.userId]),
  );
  const authors = isOwners(message, ownerId);
  return attachedIdsOf(message).filter((id) =>
    noted.has(id) ? noted.get(id) === ownerId : authors,
  );
};

/**
 * The chat attachments the owner put into the chat, from all its messages as stored: those they attached, and those
 * only cited there, by an answer of theirs (a copied chat may keep just the citation).
 */
const chatAttachmentsOfOwner = (
  messages: readonly unknown[],
  ownerId: string,
): string[] => {
  const attached = new Set(messages.flatMap(attachedIdsOf));
  return [
    ...new Set(messages.flatMap((m) => putThereByOwner(m, ownerId))),
    ...new Set(
      messages
        .filter((m) => isOwners(m, ownerId))
        .flatMap(citedIdsOf)
        .filter((id) => !attached.has(id)),
    ),
  ];
};

const loadChatFileRows = (
  conversationId: string,
): Promise<AttachmentsAndCitedRecords[]> =>
  getConversationRepository().listAttachmentsAndCitedRecords(conversationId);

const loadConversationChatAttachmentRecordIds = async (
  conversationId: string,
): Promise<string[]> =>
  collectChatAttachmentRecordIds(await loadChatFileRows(conversationId));

interface ConversationPermissionSyncOptions {
  appConfig: AppConfig;
  records: 'attachments' | 'artifacts';
  method: typeof HttpMethod.POST | typeof HttpMethod.DELETE;
  // Conversation owner. Python only grants/revokes on records this user OWNS,
  // so callers must have verified ownership or sharing in Mongo first.
  grantorUserId: string;
  orgId: string;
  body: Record<string, unknown>;
  requestId?: string;
  conversationId?: string;
  timeoutMs?: number;
  maxAttempts?: number;
}

/** One call to the query service's record-permission route: resolves on any status, rejects on a transport failure. */
const requestConversationRecordPermissions = async ({
  appConfig,
  records,
  method,
  grantorUserId,
  orgId,
  body,
  timeoutMs = CONVERSATION_PERMISSION_SYNC_TIMEOUT_MS,
  maxAttempts,
}: ConversationPermissionSyncOptions): Promise<AIServiceResponse<unknown>> => {
  const serviceToken = new AuthTokenService(
    appConfig.jwtSecret,
    appConfig.scopedJwtSecret,
  ).generateScopedToken(
    {
      userId: grantorUserId,
      orgId,
      scopes: [TokenScopes.CONVERSATION_PERMISSIONS],
    },
    '5m',
  );
  return new AIServiceCommand<unknown>({
    uri: `${appConfig.aiBackend}/api/v1/chat/${records}/permissions`,
    method,
    headers: {
      Authorization: `Bearer ${serviceToken}`,
      'Content-Type': 'application/json',
    },
    body,
    timeoutMs,
    maxAttempts,
  }).execute();
};

const isSuccess = (statusCode: number): boolean =>
  statusCode >= 200 && statusCode < 300;

const isTimeout = (error: unknown): boolean => {
  const name = (error as { name?: unknown } | null)?.name;
  return name === 'TimeoutError' || name === 'AbortError';
};

/**
 * Best-effort: a failure is logged and never fails the share, the view, or an unshare already written. Returns how the
 * call went, for a breaker: any answer the service gave is `ok`, a 5xx or a transport failure `failed`, and a timeout
 * counts as one only when its timer fired on time (`timeoutOutcome`).
 */
const syncConversationRecordPermissions = async (
  options: ConversationPermissionSyncOptions,
): Promise<CheckOutcome> => {
  const { requestId, conversationId, records, method } = options;
  const logContext = { requestId, conversationId, records, method };
  const budget = options.timeoutMs ?? CONVERSATION_PERMISSION_SYNC_TIMEOUT_MS;
  const sent = Date.now();
  try {
    const response = await requestConversationRecordPermissions(options);
    if (!isSuccess(response.statusCode)) {
      logger.warn('Conversation record permission sync rejected', {
        ...logContext,
        statusCode: response.statusCode,
        response: response.data,
      });
    }
    return response.statusCode >= 500 ? 'failed' : 'ok';
  } catch (error: unknown) {
    logger.warn('Conversation record permission sync failed', {
      ...logContext,
      error: error instanceof Error ? error.message : String(error),
    });
    return isTimeout(error)
      ? timeoutOutcome(budget, Date.now() - sent - budget)
      : 'failed';
  }
};

/**
 * The breaker of this process's syncs on a view: while the query service keeps failing them, a viewer's read stops
 * waiting on them (they are best effort), and the service gets room to recover.
 */
export const viewSyncBreaker = new CircuitBreaker();

/** A view's sync, unless its breaker is open: then it is left for a later view, at once. */
const syncOnView = async (
  options: ConversationPermissionSyncOptions,
): Promise<void> => {
  const ticket = viewSyncBreaker.allow();
  if (ticket === undefined) {
    logger.debug(
      'Conversation record permission sync skipped while the query service keeps failing',
      {
        requestId: options.requestId,
        conversationId: options.conversationId,
        records: options.records,
      },
    );
    return;
  }
  const change = viewSyncBreaker.record(
    ticket,
    await syncConversationRecordPermissions(options),
  );
  if (change === 'opened') {
    logger.warn(
      'Conversation record permission syncs keep failing; views skip them for 15 s',
    );
  } else if (change === 'closed') {
    logger.info('Conversation record permission syncs answer again');
  }
};

const UNSHARE_OPERATION = 'Unshare conversation';

/** An unshare's revoke: anything but a 2xx fails the unshare (an outage keeps its Retry-After). */
const requireRecordPermissionsRevoked = async (
  options: ConversationPermissionSyncOptions,
): Promise<void> => {
  let response: AIServiceResponse<unknown>;
  try {
    response = await requestConversationRecordPermissions(options);
  } catch (error) {
    throw handleBackendError(error, UNSHARE_OPERATION);
  }
  if (isSuccess(response.statusCode)) return;
  // Node writes this request's body and token, so a 4xx is our fault, not the owner's:
  // relaying a 401 would send the owner's browser to re-login.
  throw response.statusCode < 500
    ? withCause(
        markClientSafe(
          new InternalServerError(serverFailureMessage(UNSHARE_OPERATION)),
        ),
        { status: response.statusCode },
      )
    : handleBackendError(response, UNSHARE_OPERATION);
};

/** The DELETEs that take an unshare's people off the conversation's attachments (when it has any) and artifacts. */
const revokesFor = (
  change: ShareChange,
  attachmentRecordIds: readonly string[],
): ConversationPermissionSyncOptions[] =>
  // Only a file's owner can take it back, as only they give it (`viewed`): in a chat taken over, each earlier owner too.
  [...new Set([change.ownerId, ...(change.earlierOwnerIds ?? [])])].flatMap(
    (ownerId) => revokesInNameOf(ownerId, change, attachmentRecordIds),
  );

const revokesInNameOf = (
  grantorUserId: string,
  change: ShareChange,
  attachmentRecordIds: readonly string[],
): ConversationPermissionSyncOptions[] => {
  const grantor = {
    appConfig: change.appConfig,
    method: HttpMethod.DELETE,
    grantorUserId,
    orgId: change.orgId,
    requestId: change.requestId,
    conversationId: change.conversationId,
  } as const;
  const userIds = [...change.userIds];
  return [
    ...(attachmentRecordIds.length > 0
      ? [
          {
            ...grantor,
            records: 'attachments' as const,
            body: { userIds, recordIds: [...attachmentRecordIds] },
          },
        ]
      : []),
    {
      ...grantor,
      records: 'artifacts' as const,
      body: { conversationId: change.conversationId, userIds },
    },
  ];
};

export interface ShareChange {
  appConfig: AppConfig;
  conversationId: string;
  /** The conversation's owner, who grants on the records they own. */
  ownerId: string;
  /** For an unshare, whose chat it was before (`earlierOwnersOf`). */
  earlierOwnerIds?: readonly string[];
  orgId: string;
  userIds: readonly string[];
  requestId?: string;
}

export interface ConversationView {
  appConfig: AppConfig;
  conversationId: string;
  ownerId: string;
  /** Whose chat it was before (`earlierFileOwnersOf`): the files they left in it are still theirs. */
  earlierOwnerIds?: readonly string[];
  viewerId: string;
  orgId: string;
  /** 1 for the newest page. */
  page: number;
  /** The messages of the page being returned. */
  messages: unknown[];
  requestId?: string;
}

/**
 * How people a conversation is shared with get to read its attachments and artifacts. Every call but `revoke` is
 * best effort: a failure is logged and never fails the share, the unshare or the read.
 */
export interface IChatContentAccess {
  shared(change: ShareChange): Promise<void>;
  /**
   * Before an unshare is written: takes back what the people losing access were given. Anything but a yes from the
   * query service throws (an outage keeps its Retry-After), and the unshare is not written: the people stay listed,
   * so the owner can try again.
   */
  revoke(change: ShareChange): Promise<void>;
  /**
   * After the unshare is written: the same again, best effort, so a view that read the old list and granted while
   * the revoke ran is undone.
   */
  unshared(change: ShareChange): Promise<void>;
  /** Someone opened a page of the conversation. */
  viewed(view: ConversationView): Promise<void>;
}

/**
 * Grants recipients READER on the conversation's attachments (message chips and ATTACHMENTS
 * citations) and artifacts in the graph when it is shared, and revokes them on unshare: first
 * required, then once more after the unshare is written. Sharing only grants on records that
 * existed at share time, so a viewer is caught up as they read.
 */
export class RecordPermissionChatContentAccess implements IChatContentAccess {
  /** The attachments each unshare's revoke read, for its repeat when they can't be read again. */
  private readonly revoked = new WeakMap<ShareChange, string[]>();

  shared(change: ShareChange): Promise<void> {
    return this.grant(change);
  }

  async revoke(change: ShareChange): Promise<void> {
    const attachmentRecordIds = await loadConversationChatAttachmentRecordIds(
      change.conversationId,
    );
    this.revoked.set(change, attachmentRecordIds);
    // Attachments first, then artifacts; the first refusal ends it.
    for (const revoke of revokesFor(change, attachmentRecordIds)) {
      await requireRecordPermissionsRevoked(revoke);
    }
  }

  async unshared(change: ShareChange): Promise<void> {
    const earlier = this.revoked.get(change) ?? [];
    this.revoked.delete(change);
    // Read again: an attachment may have been added while the revokes ran. The unshare is written, so a failed
    // read is only logged, and the repeat takes the list the revoke read.
    const attachmentRecordIds = await loadConversationChatAttachmentRecordIds(
      change.conversationId,
    ).catch((error: unknown) => {
      logger.warn(
        'Could not re-read chat attachments after unshare; repeating the revoke on the earlier list',
        {
          requestId: change.requestId,
          conversationId: change.conversationId,
          errorType: error instanceof Error ? error.name : typeof error,
        },
      );
      return earlier;
    });
    // It only has to beat a view's grant, so it gets the view's budget.
    for (const revoke of revokesFor(change, attachmentRecordIds)) {
      await syncConversationRecordPermissions({
        ...revoke,
        timeoutMs: CONVERSATION_VIEW_PERMISSION_SYNC_TIMEOUT_MS,
        maxAttempts: 1,
      });
    }
  }

  async viewed(view: ConversationView): Promise<void> {
    const { ownerId, earlierOwnerIds = [], viewerId } = view;
    if (!ownerId) return;
    // Only a file's owner can give it, so a chat taken over asks for each: its new owner is a reader of the files the
    // earlier ones left in it.
    const owners = new Set([ownerId, ...earlierOwnerIds]);
    owners.delete(viewerId);
    const opened = Date.now();
    const lookupsEnd = opened + CONVERSATION_VIEW_LOOKUP_TIMEOUT_MS;
    const asks = (
      await Promise.all(
        [...owners].map((owner) => this.syncsOnView(view, owner, lookupsEnd)),
      )
    ).flat();
    /** The syncs that start now, each with what is left of the view's budget but `kept`, which later ones need. */
    const send = (
      syncs: ConversationPermissionSyncOptions[],
      kept = 0,
    ): Promise<unknown[]> => {
      const left =
        CONVERSATION_VIEW_PERMISSION_SYNC_TIMEOUT_MS -
        (Date.now() - opened) -
        kept;
      // A late timer may have used a little more: the call still goes out.
      const timeoutMs = Math.max(left, CONVERSATION_VIEW_LAST_SYNC_TIMEOUT_MS);
      return Promise.all(
        syncs.map((sync) => syncOnView({ ...sync, timeoutMs })),
      );
    };
    if (earlierOwnerIds.length === 0) {
      // Side by side: a slow service holds the read for one sync's budget, and none while they keep failing.
      await send(asks);
      return;
    }
    // Every owner's attachments first: a file made from one is given only to a reader of it, and one owner's file may
    // come from another's attachment.
    await send(
      asks.filter((ask) => ask.records === 'attachments'),
      CONVERSATION_VIEW_LAST_SYNC_TIMEOUT_MS,
    );
    await send(asks.filter((ask) => ask.records === 'artifacts'));
  }

  /** What a view asks for in one file owner's name. */
  private async syncsOnView(
    view: ConversationView,
    fileOwnerId: string,
    lookupsEnd: number,
  ): Promise<ConversationPermissionSyncOptions[]> {
    const { appConfig, conversationId, viewerId, orgId, requestId } = view;
    const grantor = {
      appConfig,
      method: HttpMethod.POST,
      grantorUserId: fileOwnerId,
      orgId,
      requestId,
      conversationId,
      maxAttempts: 1,
    } as const;
    const syncs: ConversationPermissionSyncOptions[] = [];
    // Awaited so the edges exist before the client requests artifact content; older pages carry
    // no new artifacts and skip it.
    if (view.page === 1) {
      syncs.push({
        ...grantor,
        records: 'artifacts',
        body: { conversationId, userIds: [viewerId] },
      });
    }
    // On every page the viewer loads: an attachment added after the share can already sit on an older page.
    const takenOver = fileOwnerId !== view.ownerId;
    const attachmentRecordIds =
      (view.earlierOwnerIds ?? []).length === 0
        ? await this.ownersFilesOnPage(view, lookupsEnd)
        : await this.heldFor(
            view,
            fileOwnerId,
            takenOver && view.page === 1
              ? await this.attachmentsOfTheChat(view, lookupsEnd)
              : collectChatAttachmentRecordIds(view.messages),
            lookupsEnd,
          );
    if (attachmentRecordIds.length > 0) {
      syncs.push({
        ...grantor,
        records: 'attachments',
        body: { userIds: [viewerId], recordIds: attachmentRecordIds },
      });
    }
    return syncs;
  }

  /** Every page's: a file made in the chat may come from an attachment on a page the viewer has not loaded. */
  private async attachmentsOfTheChat(
    view: ConversationView,
    lookupsEnd: number,
  ): Promise<string[]> {
    try {
      return await withTimeout(
        loadConversationChatAttachmentRecordIds(view.conversationId),
        lookupsEnd - Date.now(),
      );
    } catch (error) {
      logger.warn(
        "Could not read a chat's attachments on view; asking for this page's",
        {
          requestId: view.requestId,
          conversationId: view.conversationId,
          errorType: error instanceof Error ? error.name : typeof error,
        },
      );
      return collectChatAttachmentRecordIds(view.messages);
    }
  }

  /** Of `recordIds`, those a chat with earlier owners holds for one of them, or for its owner now (`listOwnedChatsHolding`). */
  private async heldFor(
    { orgId, conversationId, requestId }: ConversationView,
    fileOwnerId: string,
    recordIds: readonly string[],
    lookupsEnd: number,
  ): Promise<string[]> {
    if (recordIds.length === 0) return [];
    try {
      const chats = await withTimeout(
        getConversationRepository().listOwnedChatsHolding(
          orgId,
          recordIds.map((recordId) => ({ recordId, ownerId: fileOwnerId })),
        ),
        lookupsEnd - Date.now(),
      );
      return (
        chats.find((chat) => chat.sessionId === conversationId)?.recordIds ?? []
      );
    } catch (error) {
      logger.warn(
        "Could not read who put a chat's attachments into it on view; asking for none",
        {
          requestId,
          conversationId,
          errorType: error instanceof Error ? error.name : typeof error,
        },
      );
      return [];
    }
  }

  /** Of the page's attachments, those the owner put into the chat. */
  private async ownersFilesOnPage(
    { conversationId, ownerId, messages, requestId }: ConversationView,
    lookupsEnd: number,
  ): Promise<string[]> {
    const onPage = collectChatAttachmentRecordIds(messages);
    if (onPage.length === 0) return [];
    // From the stored messages: the page does not say who put a file there, and a cited one may be on another page.
    try {
      const rows = await withTimeout(
        loadChatFileRows(conversationId),
        lookupsEnd - Date.now(),
      );
      const ofOwner = new Set(chatAttachmentsOfOwner(rows, ownerId));
      return onPage.filter((id) => ofOwner.has(id));
    } catch (error) {
      logger.warn(
        "Could not read a chat's attachments on view; asking for none",
        {
          requestId,
          conversationId,
          errorType: error instanceof Error ? error.name : typeof error,
        },
      );
      return [];
    }
  }

  private async grant(change: ShareChange): Promise<void> {
    const { appConfig, conversationId, ownerId, orgId, requestId } = change;
    const userIds = [...change.userIds];
    const attachmentRecordIds = chatAttachmentsOfOwner(
      await loadChatFileRows(conversationId),
      ownerId,
    );
    const grantor = {
      appConfig,
      method: HttpMethod.POST,
      grantorUserId: ownerId,
      orgId,
      requestId,
      conversationId,
    } as const;
    if (attachmentRecordIds.length > 0) {
      await syncConversationRecordPermissions({
        ...grantor,
        records: 'attachments',
        body: { userIds, recordIds: attachmentRecordIds },
      });
    }
    await syncConversationRecordPermissions({
      ...grantor,
      records: 'artifacts',
      body: { conversationId, userIds },
    });
  }
}
