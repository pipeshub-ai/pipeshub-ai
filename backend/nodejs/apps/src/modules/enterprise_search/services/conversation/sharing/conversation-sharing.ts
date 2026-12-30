import { shownTitle } from '../../../../../libs/utils/quoted-selection';
import {
  BadRequestError,
  ConflictError,
  NotFoundError,
} from '../../../../../libs/errors/http.errors';
import { idOf, isValidId } from '../../../../../libs/repositories/ids';
import {
  getConversationRepository,
  type ChatSessionDto,
  type SessionScope,
  type SessionShareDto,
} from '../../../../../libs/repositories/conversation';
import { earlierOwnersOf } from '../../../../../libs/repositories/conversation/chat-files';
import { createUnitOfWork } from '../../../../../libs/repositories/doc-store';
import type { Tx } from '../../../../../libs/repositories/uow';
import { getUserRepository } from '../../../../../libs/repositories/user';
import { CallerIdentity } from '../../../../../libs/types/caller-identity';
import { AppConfig } from '../../../../tokens_manager/config/config';
import type {
  ParticipantsChanged,
  SessionParticipantRecorder,
} from '../../../../agent-harness/ports/session-participants';
import {
  inDurableTransaction,
  type StoreSession,
} from '../../../../../libs/repositories/agent-harness/durable-transaction';
import { sessionParticipantsOf } from '../../../../../libs/repositories/agent-harness/session-roles/mongo';
import {
  persistableSharedWith,
  sharedWithUserId,
  userSharedWithRows,
} from '../../../utils/utils';
import { notifyChatShared } from '../../../utils/share-notification';
import {
  announceSectionChange,
  admittedWithoutCheck,
  announceToReaders,
  checkChatReaders,
} from '../../../utils/chat-section-change';
import { AccessLevel } from '../domain/types';
import { ShareChange } from './chat-content-access';
import { ConversationAccessGrant } from '../http/conversation-context';
import type { StoredChatRef } from '../http/conversation-guards';
import { conversationExtensions } from '../conversation-extensions';
import { tellRemovedFromChat } from './shared-chat-notices';

/** What the `/share` and `/unshare` responses are built from. */
export interface ConversationShareResult {
  id: unknown;
  isShared: boolean | undefined;
  shareLink?: string;
  sharedWith: unknown;
  /** The level that was stored. */
  appliedAccessLevel: AccessLevel;
}

/**
 * The harness's record of who may read a conversation (SS1), asked per request by the route; undefined while the
 * harness is off. Given one, a share and its record commit in one durable transaction, or neither does.
 */
export type ParticipantRecorder = SessionParticipantRecorder<StoreSession>;

/** The `/share` and `/unshare` routes' write. */
export interface IConversationSharing {
  share(
    grant: ConversationAccessGrant,
    identity: CallerIdentity,
    userIds: readonly string[],
    accessLevel?: AccessLevel,
    participants?: ParticipantRecorder,
  ): Promise<ConversationShareResult>;
  unshare(
    grant: ConversationAccessGrant,
    identity: CallerIdentity,
    userIds: readonly string[],
    participants?: ParticipantRecorder,
  ): Promise<ConversationShareResult>;
}

/** A share write and who may read the conversation before and after it (SS1). */
interface ParticipantChange {
  result: ConversationShareResult;
  updated: ChatSessionDto;
}

/** What a share write stores: the share rows, and the shared flag and link when they change. */
interface SharingPatch {
  isShared?: boolean;
  sharedWith: SessionShareDto[];
  clearShareLink?: boolean;
}

const toResult = (
  doc: ChatSessionDto,
  appliedAccessLevel: AccessLevel,
): ConversationShareResult => ({
  id: doc._id,
  isShared: doc.isShared,
  shareLink: doc.shareLink,
  sharedWith: doc.sharedWith,
  appliedAccessLevel,
});

/** Plain chats and agent chats share one collection: the kind keeps a share on its own kind. */
const kindScope = (grant: ConversationAccessGrant): SessionScope =>
  grant.session.agentKey !== undefined
    ? { kind: 'agent', agentKey: grant.session.agentKey }
    : { kind: 'chat' };

/** The granted conversation as stored now, while it is still live in the caller's org; held until `tx` ends. */
const findConversation = (
  grant: ConversationAccessGrant,
  identity: CallerIdentity,
  tx?: Tx,
): Promise<ChatSessionDto | null> =>
  getConversationRepository().findGranted(
    kindScope(grant),
    grant.session._id.toString(),
    identity.orgId,
    tx,
  );

/** Owner and user shares as the harness reads roles; team rows name no user. */
const participantsOf = (doc: ChatSessionDto): ParticipantsChanged['before'] =>
  sessionParticipantsOf({
    userId: doc.userId,
    isShared: doc.isShared,
    sharedWith: userSharedWithRows(persistableSharedWith(doc.sharedWith)),
  });

/** The chat as the read rule looks it up. */
const storedRefOf = (
  grant: ConversationAccessGrant,
  identity: CallerIdentity,
): StoredChatRef => ({
  orgId: identity.orgId,
  conversationId: grant.session._id.toString(),
  ...(grant.session.agentKey !== undefined && {
    agentKey: grant.session.agentKey,
  }),
});

/** The inbound request's id, for the participant record's log line (never journaled). */
const requestIdOf = (identity: CallerIdentity): { requestId?: string } => {
  const id = (identity.requestKey as { context?: { requestId?: unknown } })
    .context?.requestId;
  return typeof id === 'string' ? { requestId: id } : {};
};

/** A share change that read a chat another change then wrote: applied again on a fresh read (`retrying`). */
class SharingRaceLost extends ConflictError {}

/** How many times a share change is applied before it answers a conflict. */
const SHARE_ATTEMPTS = 3;

/**
 * Whether the caller may still change who the chat is shared with, on the chat as just read: the guard granted it on an
 * earlier read (who started a chat never changes). As the owner, they must still own it; otherwise they must still be
 * listed on it.
 */
const stillMayShare = (
  grant: ConversationAccessGrant,
  fresh: ChatSessionDto,
  callerId: string,
): boolean =>
  grant.role === 'owner' || grant.via.some((path) => path.type === 'owner')
    ? fresh.userId === callerId
    : userSharedWithRows(persistableSharedWith(fresh.sharedWith)).some(
        (row) =>
          (sharedWithUserId(row) ?? '').toLowerCase() ===
          callerId.toLowerCase(),
      );

/** The chat as read in the change's unit, refused when it is gone or the caller lost the right to share it. */
const freshGranted = async (
  grant: ConversationAccessGrant,
  identity: CallerIdentity,
  tx: Tx,
): Promise<ChatSessionDto> => {
  const conversation = await findConversation(grant, identity, tx);
  if (!conversation || !stillMayShare(grant, conversation, identity.userId)) {
    throw new NotFoundError('Conversation not found or unauthorized');
  }
  return conversation;
};

/** An ObjectId is hex, so 'ABC' and 'abc' name the same user: compare and de-duplicate on one form. */
const normalizedIds = (userIds: readonly string[]): string[] => [
  ...new Set(userIds.map((id) => id.toLowerCase())),
];

/**
 * Sharing with users: whole-array writes, each recipient stored with the level asked for (`read`
 * unless `write` is asked; an agent chat only `read`). Recipients are given read access to the
 * conversation's attachments and artifacts once the write is committed. An unshare takes it back
 * before the write, and the write waits on it: a refused revoke answers an error and leaves the
 * people listed, so the owner can try again; once written, the revoke is repeated. People newly
 * given access are notified. With the harness's participant recorder, the write and its record
 * commit together.
 */
export class ConversationSharing implements IConversationSharing {
  constructor(
    private readonly appConfig: AppConfig,
    private readonly rsAvailable: boolean,
  ) {}

  async share(
    grant: ConversationAccessGrant,
    identity: CallerIdentity,
    requestedIds: readonly string[],
    accessLevel?: AccessLevel,
    participants?: ParticipantRecorder,
  ): Promise<ConversationShareResult> {
    const userIds = normalizedIds(requestedIds);
    // The owner already reads the chat; listed as a reader, they would make it count as read by others.
    if (userIds.includes(identity.userId.toLowerCase())) {
      throw new BadRequestError(
        'You cannot share a conversation with yourself',
      );
    }
    if (grant.session.agentKey !== undefined) {
      if (accessLevel !== undefined && accessLevel !== 'read') {
        throw new BadRequestError(
          "Agent conversations can only be shared with 'read' access",
        );
      }
    }
    // Checked before the transaction opens: one query, and no lookup while it is held.
    await this.assertOrgUsers(userIds, identity);
    // A write share is stored as write (OWD-19); the guards decide what each level may do.
    const level: AccessLevel = accessLevel ?? 'read';
    const validUsers = userIds.map((id) => ({
      userId: id,
      accessLevel: level,
    }));
    let newlySharedIds: string[] = [];
    let title: string | undefined;
    let projectId: string | undefined;
    const result = await this.withParticipantRecord(
      participants,
      grant,
      identity,
      async (tx, before) => {
        const conversation = await freshGranted(grant, identity, tx);
        // Read before the merge below, which edits the shares in place.
        before(conversation);
        title = shownTitle(conversation.title);
        projectId = conversation.projectId?.toString();
        const existingSharedWith = persistableSharedWith(
          conversation.sharedWith,
        );
        // Only users who did not already have access are told; re-sharing is not news.
        const alreadyShared = new Set(
          userSharedWithRows(existingSharedWith).map((share) =>
            (sharedWithUserId(share) ?? '').toLowerCase(),
          ),
        );
        newlySharedIds = userIds.filter((id) => !alreadyShared.has(id));
        const existingUserMap = new Map(
          userSharedWithRows(existingSharedWith).map(
            (share) => [sharedWithUserId(share) ?? '', share] as const,
          ),
        );
        const mergedSharedWith = [...existingSharedWith];
        for (const newUser of validUsers) {
          const existingUser = existingUserMap.get(newUser.userId);
          if (existingUser) {
            existingUser.accessLevel = newUser.accessLevel;
          } else {
            mergedSharedWith.push(newUser);
          }
        }
        return this.write(
          grant,
          conversation,
          { isShared: true, sharedWith: mergedSharedWith },
          tx,
          level,
        );
      },
    );
    await conversationExtensions().content.shared(
      this.shareChange(grant, identity, userIds),
    );
    const conversationId = grant.session._id.toString();
    // A row the read rule does not count (an archived agent chat's) gives no access: its person hears nothing of it.
    // The owner is asked about in the same check, as the rule decides for them too.
    const readers =
      newlySharedIds.length > 0 || projectId !== undefined
        ? await checkChatReaders(
            storedRefOf(grant, identity),
            [grant.session.userId, ...newlySharedIds],
            2,
          )
        : [];
    // A check that could not run is not "nobody may read": the share is saved, so those it admits by itself are told.
    const reached = readers
      ? newlySharedIds.filter((id) => readers.includes(id))
      : [...admittedWithoutCheck(grant.session, newlySharedIds)];
    await notifyChatShared({
      orgId: identity.orgId,
      ownerId: identity.userId,
      recipientIds: reached,
      conversationId,
      chatTitle: title,
      agentKey: grant.session.agentKey,
      projectId,
    });
    // The owner's project sidebar files the chat as shared now, and the people it reached list it there.
    announceSectionChange({
      conversationId,
      projectId,
      readers: readers ?? [],
    });
    return result;
  }

  async unshare(
    grant: ConversationAccessGrant,
    identity: CallerIdentity,
    requestedIds: readonly string[],
    participants?: ParticipantRecorder,
  ): Promise<ConversationShareResult> {
    requestedIds.forEach((id) => {
      if (!isValidId(id)) {
        throw new BadRequestError(`Invalid user ID format: ${id}`);
      }
    });
    const userIds = normalizedIds(requestedIds);
    // Revoke before the list changes: a refused revoke leaves the people listed, so the owner can retry. A chat
    // that is gone asks the query service nothing.
    const shared = await findConversation(grant, identity);
    if (!shared) {
      throw new NotFoundError('Conversation not found or unauthorized');
    }
    const change = {
      ...this.shareChange(grant, identity, userIds),
      earlierOwnerIds: earlierOwnersOf(shared),
    };
    await conversationExtensions().content.revoke(change);
    let projectId: string | undefined;
    const result = await this.withParticipantRecord(
      participants,
      grant,
      identity,
      async (tx, before) => {
        const conversation = await freshGranted(grant, identity, tx);
        before(conversation);
        projectId = conversation.projectId?.toString();
        const updatedSharedWith = persistableSharedWith(
          conversation.sharedWith,
        ).filter((share) => {
          const id = sharedWithUserId(share);
          return id === undefined || !userIds.includes(id.toLowerCase());
        });
        const patch: SharingPatch = {
          sharedWith: updatedSharedWith,
          ...(updatedSharedWith.length === 0 && {
            isShared: false,
            clearShareLink: true,
          }),
        };
        return this.write(grant, conversation, patch, tx, 'read');
      },
    );
    // Again after the commit: a view that read the old list may have granted in between.
    await conversationExtensions().content.unshared(change);
    // The owner, and those taken out who still read the chat through its project: it stays in their list, read only.
    await announceToReaders(storedRefOf(grant, identity), projectId, [
      grant.session.userId,
      ...userIds,
    ]);
    tellRemovedFromChat(grant.session, identity, userIds);
    return result;
  }

  private shareChange(
    grant: ConversationAccessGrant,
    identity: CallerIdentity,
    userIds: readonly string[],
  ): ShareChange {
    return {
      appConfig: this.appConfig,
      conversationId: grant.session._id.toString(),
      ownerId: identity.userId,
      orgId: identity.orgId,
      userIds,
      ...requestIdOf(identity),
    };
  }

  private async write(
    grant: ConversationAccessGrant,
    read: ChatSessionDto,
    patch: SharingPatch,
    tx: Tx,
    appliedAccessLevel: AccessLevel,
  ): Promise<ParticipantChange> {
    // Only while the chat is as it was read: a share change made meanwhile (without a transaction, on a single MongoDB
    // server) is never overwritten with a list read before it.
    const updated = await getConversationRepository().setSharing(
      kindScope(grant),
      grant.session._id.toString(),
      {
        ...patch,
        aclBump: conversationExtensions().acl.versionBump(),
        orgId: read.orgId,
        ...(typeof read.rev === 'number' && { expectedRev: read.rev }),
      },
      tx,
    );
    if (!updated) {
      throw new SharingRaceLost(
        'The conversation was shared or unshared meanwhile; try again',
      );
    }
    return { result: toResult(updated, appliedAccessLevel), updated };
  }

  /**
   * Runs a share change, and when it lost a race to another change of the same chat (it read the chat before the other
   * wrote), runs it again on a fresh read: adding or removing people is the same intent whatever the list now holds.
   * Answers a conflict only when every attempt lost.
   */
  private async withParticipantRecord(
    recorder: ParticipantRecorder | undefined,
    grant: ConversationAccessGrant,
    identity: CallerIdentity,
    change: (
      tx: Tx,
      before: (conversation: ChatSessionDto) => void,
    ) => Promise<ParticipantChange>,
  ): Promise<ConversationShareResult> {
    for (let attempt = 1; ; attempt += 1) {
      try {
        return await this.recordedChange(recorder, grant, identity, change);
      } catch (error) {
        if (!(error instanceof SharingRaceLost) || attempt >= SHARE_ATTEMPTS)
          throw error;
        // A short, jittered pause, so two changes that met do not meet again.
        await new Promise((resolve) =>
          setTimeout(resolve, attempt * (10 + Math.random() * 30)),
        );
      }
    }
  }

  /**
   * Runs a share change with the harness's record of who may read the conversation (SS1): the
   * change and its record commit in one durable transaction of the document store, or neither
   * does. Without a recorder (the harness off) the change runs in its own unit of work.
   * `before` takes the conversation as it was read, ahead of any edit.
   */
  private async recordedChange(
    recorder: ParticipantRecorder | undefined,
    grant: ConversationAccessGrant,
    identity: CallerIdentity,
    change: (
      tx: Tx,
      before: (conversation: ChatSessionDto) => void,
    ) => Promise<ParticipantChange>,
  ): Promise<ConversationShareResult> {
    if (recorder === undefined) {
      return (
        await createUnitOfWork(this.rsAvailable).run((tx) =>
          change(tx, () => {}),
        )
      ).result;
    }
    return inDurableTransaction(async (tx) => {
      let before: ParticipantsChanged['before'] | undefined;
      const { result, updated } = await change(tx, (conversation) => {
        before = participantsOf(conversation);
      });
      await recorder.participantsChanged(
        {
          orgId: identity.orgId,
          sessionId: grant.session._id.toString(),
          actorId: identity.userId,
          before: before ?? participantsOf(updated),
          after: participantsOf(updated),
          ...requestIdOf(identity),
        },
        tx,
      );
      return result;
    });
  }

  /** Read from the document store, so a share works with a token that carries no user:read scope. */
  private async assertOrgUsers(
    userIds: readonly string[],
    identity: CallerIdentity,
  ): Promise<void> {
    const invalid = userIds.find((id) => !isValidId(id));
    if (invalid !== undefined) {
      throw new BadRequestError(`Invalid user ID format: ${invalid}`);
    }
    const orgUserIds = new Set(
      (
        await getUserRepository().listLiveByIds(identity.orgId, [...userIds])
      ).map((user) => idOf(user._id)),
    );
    const unknownId = userIds.find((id) => !orgUserIds.has(id));
    if (unknownId !== undefined) {
      throw new BadRequestError(`User not found: ${unknownId}`);
    }
  }
}
