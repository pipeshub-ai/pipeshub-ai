import type { KeyValueStoreService } from '../../../libs/services/keyValueStore.service';

/**
 * A person's own choices for the chat's context panel, kept in the config store under their org and id (as the
 * demo-data choice is), so they follow the person across browsers on either document store.
 */
export interface ChatPanelPreference {
  /** The panel starts open in every chat; off by default. */
  openByDefault: boolean;
  /** The panel has opened once by itself, to show it exists; never again after. */
  introSeen: boolean;
}

const DIRECTORY = '/services/chatPanel/';
// One key per choice, so two writes at once never undo each other.
const keyOf = (
  orgId: string,
  userId: string,
  choice: keyof ChatPanelPreference,
): string => `${DIRECTORY}${orgId}/users/${userId}/${choice}`;

// The store keeps strings only.
const ON = 'true';
const isOn = (stored: unknown): boolean => stored === ON;

export async function readChatPanelPreference(
  kv: KeyValueStoreService,
  orgId: string,
  userId: string,
): Promise<ChatPanelPreference> {
  const [openByDefault, introSeen] = await Promise.all([
    kv.get<unknown>(keyOf(orgId, userId, 'openByDefault')),
    kv.get<unknown>(keyOf(orgId, userId, 'introSeen')),
  ]);
  return { openByDefault: isOn(openByDefault), introSeen: isOn(introSeen) };
}

/**
 * Stored only when on, so a person who never chose reads the default (off). The intro is never unseen. A key is
 * written only when it changes, and only if still absent: a store that keeps a key encrypted refuses to overwrite it,
 * and a request that loses the race to another tab finds it already on.
 */
export async function writeChatPanelPreference(
  kv: KeyValueStoreService,
  orgId: string,
  userId: string,
  change: Partial<ChatPanelPreference>,
): Promise<ChatPanelPreference> {
  const now = await readChatPanelPreference(kv, orgId, userId);
  if (change.openByDefault === true && !now.openByDefault)
    await kv.compareAndSet<string>(
      keyOf(orgId, userId, 'openByDefault'),
      null,
      ON,
    );
  if (change.openByDefault === false && now.openByDefault)
    await kv.delete(keyOf(orgId, userId, 'openByDefault'));
  if (change.introSeen === true && !now.introSeen)
    await kv.compareAndSet<string>(keyOf(orgId, userId, 'introSeen'), null, ON);
  return readChatPanelPreference(kv, orgId, userId);
}
