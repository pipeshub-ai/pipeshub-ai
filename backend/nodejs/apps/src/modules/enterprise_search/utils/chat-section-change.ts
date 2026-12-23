import { Logger } from '../../../libs/services/logger.service';
import { NotificationContainer } from '../../notification/container/notification.container';
import type {
  ShareAdmittedChat,
  StoredChatRef,
} from '../services/conversation/http/conversation-guards';
import {
  admittedByDefaultShare,
  readersByDefaultRule,
} from '../services/conversation/http/default-conversation-guards';
import { userSharedWithRows, sharedWithUserId } from './utils';

const logger = Logger.getInstance({ service: 'Chat Section Change' });

/**
 * The socket event that tells a person's open tabs that one of a project's chats may have changed section in their
 * project sidebar ("Shared chats" / "Your chats"), or come into it: people were added to it or taken out, or it was
 * made readable by the project or private again. It names the chat and its project only, never a title or a message:
 * the sidebar reads its rows again through the project's list route, which checks access.
 */
export const CHAT_SECTION_CHANGED_EVENT = 'chatSectionChanged';

/** What the event carries. */
export interface ChatSectionChanged {
  conversationId: string;
  projectId: string;
}

export interface SectionChange {
  conversationId: string;
  /** A string or a store id; absent for a chat in no project, which no project sidebar lists, so nobody is told. */
  projectId?: unknown;
  /**
   * Who is told, by user id: only people who can read the chat after the change, as {@link chatReadersAmong} admits
   * them (its owner included), never someone it was taken from.
   */
  readers: readonly unknown[];
}

/** A string, or a store id's text; '' for anything else, so a value that is not an id never names a room. */
function idOf(value: unknown): string {
  if (typeof value === 'string') return value;
  if (value === null || typeof value !== 'object') return '';
  const text = (value as { toString(): string }).toString();
  return text === '[object Object]' ? '' : text;
}

/**
 * Tells each reader's open tabs, on every server, once the change is saved. Not held for someone with no tab open:
 * their sidebar reads the list when it next opens. Never throws, since the change is already saved.
 */
export function announceSectionChange(change: SectionChange): void {
  const projectId = idOf(change.projectId);
  const { conversationId } = change;
  if (projectId === '' || conversationId === '') return;
  const readers = new Set(change.readers.map(idOf).filter((id) => id !== ''));
  if (readers.size === 0) return;
  const sockets = NotificationContainer.getNotificationService();
  if (!sockets) return;
  const payload: ChatSectionChanged = { conversationId, projectId };
  for (const userId of readers) {
    try {
      sockets.emitToRoom(userId, CHAT_SECTION_CHANGED_EVENT, payload);
    } catch {
      logger.warn('chat_section_change.emit_failed', {
        conversation_id: conversationId,
      });
    }
  }
}

/** Of `userIds`, those who may read the stored chat now, by the read routes' own rule; batched for all of them. */
export type ChatReaders = (
  chat: StoredChatRef,
  userIds: readonly string[],
) => Promise<readonly string[]>;

/** Of `userIds`, people a share was just saved for, those it admits with nothing to read (`admittedByShare`). */
export type ShareAdmits = (
  chat: ShareAdmittedChat,
  userIds: readonly string[],
) => readonly string[];

let readers: ChatReaders | undefined;
let shareAdmits: ShareAdmits | undefined;

/**
 * Set where the routes' guards are bound, so the check is theirs; undefined restores the default policy's rule. A check
 * of its own that comes without `admits` admits nobody when it fails.
 */
export function useChatReaders(
  next: ChatReaders | undefined,
  admits?: ShareAdmits,
): void {
  readers = next;
  shareAdmits = admits;
}

/** Who of `userIds`, just shared with, is still told when the reader check failed: only those the policy vouches for. */
export function admittedWithoutCheck(
  chat: ShareAdmittedChat,
  userIds: readonly string[],
): readonly string[] {
  if (readers === undefined) return admittedByDefaultShare(chat, userIds);
  return shareAdmits?.(chat, userIds) ?? [];
}

/**
 * Of `userIds` (the people a change concerns, its owner too), those who can read it now, as the read routes decide it:
 * a share row stored on a chat the rule does not read it through grants nothing, so it tells them nothing. Run after the
 * change commits, once for all of them; none asked, nothing read. A failed check tells nobody: the change is saved,
 * and their lists show it on their next read.
 */
export async function chatReadersAmong(
  chat: StoredChatRef,
  userIds: readonly unknown[],
): Promise<string[]> {
  return (await checkChatReaders(chat, userIds)) ?? [];
}

/**
 * {@link chatReadersAmong} for a caller that must tell "nobody" from "could not check": undefined once the check has
 * failed `attempts` times, logged once.
 */
export async function checkChatReaders(
  chat: StoredChatRef,
  userIds: readonly unknown[],
  attempts = 1,
): Promise<string[] | undefined> {
  const ids = [...new Set(userIds.map(idOf).filter((id) => id !== ''))];
  if (ids.length === 0) return [];
  let failure: unknown;
  for (let attempt = 0; attempt < attempts; attempt++) {
    try {
      const admitted = new Set(
        await (readers ?? readersByDefaultRule)(chat, ids),
      );
      return ids.filter((id) => admitted.has(id));
    } catch (error) {
      failure = error;
    }
  }
  logger.warn('chat_section_change.reader_check_failed', {
    conversation_id: chat.conversationId,
    error_type: failure instanceof Error ? failure.name : typeof failure,
  });
  return undefined;
}

/**
 * After a change is saved: tells those of `people` who can read the chat now ({@link chatReadersAmong}, one check for
 * all of them, its owner too) that it changed section in `projectId`'s sidebar. A chat in no project asks nothing.
 * Never throws.
 */
export async function announceToReaders(
  chat: StoredChatRef,
  projectId: unknown,
  people: readonly unknown[],
): Promise<void> {
  if (idOf(projectId) === '') return;
  announceSectionChange({
    conversationId: chat.conversationId,
    projectId,
    readers: await chatReadersAmong(chat, people),
  });
}

/** A chat moved into a project, out of one, or from one to another, as stored before and after the move. */
export interface ProjectMove {
  chat: StoredChatRef;
  ownerId: unknown;
  before: { projectId?: unknown };
  after: {
    projectId?: unknown;
    sharedWith?: ReadonlyArray<{
      userId?: { toString(): string } | null;
    } | null>;
  };
}

/**
 * Tells the owner and the people the chat is shared with, those of them who can still read it, that it left one
 * project's sidebar and came into another's (or into, or out of, the main sidebar's lists): one event per project it
 * left or joined, after the move is saved. Project members who read it only through the project are not told, as for
 * a visibility change. Never throws.
 */
export async function announceProjectMove(move: ProjectMove): Promise<void> {
  const before = idOf(move.before.projectId);
  const after = idOf(move.after.projectId);
  if (before === after) return;
  const shared = userSharedWithRows([...(move.after.sharedWith ?? [])]).map(
    (row) => sharedWithUserId(row) ?? '',
  );
  const readers = await chatReadersAmong(move.chat, [move.ownerId, ...shared]);
  for (const projectId of [before, after]) {
    announceSectionChange({
      conversationId: move.chat.conversationId,
      projectId,
      readers,
    });
  }
}
