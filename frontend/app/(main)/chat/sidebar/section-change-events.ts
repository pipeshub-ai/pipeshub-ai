import type { Socket } from 'socket.io-client';
import { onNotificationSocket } from '@/lib/socket/notification-socket';

/**
 * The server's socket event to a person whose project chat may have changed section, or come into or left one of
 * their lists: it was shared or unshared, made readable by the project or private again, or moved into or out of a
 * project, here, in another tab or by someone else. It carries the chat's and the project's ids only.
 */
export const CHAT_SECTION_CHANGED_EVENT = 'chatSectionChanged';
/** Events that land this close together read the lists once. */
export const SECTION_CHANGE_SETTLE_MS = 250;

export interface SectionChange {
  conversationId: string;
  projectId: string;
}

function sectionChangeOf(payload: unknown): SectionChange | null {
  if (payload === null || typeof payload !== 'object') return null;
  const { projectId, conversationId } = payload as { projectId?: unknown; conversationId?: unknown };
  if (typeof conversationId !== 'string' || conversationId === '') return null;
  if (typeof projectId !== 'string' || projectId === '') return null;
  return { conversationId, projectId };
}

interface SectionChangeListener {
  /** Whether the event is about a list this caller shows. */
  accepts: (change: SectionChange) => boolean;
  /**
   * Reads the lists again. `changed` holds the chats the events named since the last read (none after a reconnect).
   * A rejection is the caller's: the next event or reconnect reads again.
   */
  reread: (changed: ReadonlySet<string>) => Promise<void>;
}

/**
 * Listens on the notification socket, and on each socket that replaces it, for section changes the caller accepts,
 * and reads its lists once for a burst of them, and once more after a read that was already out when one came (it may
 * have read the chat as it was). The server keeps nothing for a socket that is down, so a socket that comes back after
 * a drop, a new one that replaced it, and one that first connects after the caller began listening (and so after its
 * lists were read) also read once, through the same settle. Only a socket already up when listening began reads
 * nothing. Returns the stop.
 */
export function listenForSectionChanges({ accepts, reread }: SectionChangeListener): () => void {
  let timer: ReturnType<typeof setTimeout> | null = null;
  let reading = false;
  let readAgain = false;
  let stopped = false;
  let pending = new Set<string>();
  // A reconnect or a new socket asked for a read of everything: events joining the burst do not narrow it.
  let full = false;

  const read = async () => {
    timer = null;
    if (reading) {
      readAgain = true;
      return;
    }
    reading = true;
    const changed = full ? new Set<string>() : pending;
    pending = new Set();
    full = false;
    try {
      await reread(changed);
    } catch {
      // The lists on screen stay; the next event or reconnect reads again.
    } finally {
      reading = false;
      if (readAgain && !stopped) {
        readAgain = false;
        void read();
      }
    }
  };
  const settle = (everything = false) => {
    if (everything) full = true;
    if (!stopped && timer === null) timer = setTimeout(() => void read(), SECTION_CHANGE_SETTLE_MS);
  };

  const onChange = (payload: unknown) => {
    const change = sectionChangeOf(payload);
    if (stopped || change === null || !accepts(change)) return;
    pending.add(change.conversationId);
    settle();
  };
  // Set by a drop, or by a socket not yet up when it was handed over: its next connect may have missed events.
  let missed = false;
  const onDisconnect = () => {
    missed = true;
  };
  const onConnect = () => {
    if (!missed) return;
    missed = false;
    settle(true);
  };

  let listeningOn: Socket | null = null;
  // Whether the first handover, made as listening begins, is done: any socket after it came while the lists were shown.
  let begun = false;
  const detach = () => {
    listeningOn?.off(CHAT_SECTION_CHANGED_EVENT, onChange);
    listeningOn?.off('connect', onConnect);
    listeningOn?.off('disconnect', onDisconnect);
  };
  const stopSockets = onNotificationSocket((socket) => {
    detach();
    listeningOn = socket;
    if (!socket) return;
    // Events before a socket is up reach nobody. One not up yet reads when it connects. One that came up while the
    // lists were shown, unheard (it replaced the one listened on, or there was none), reads now.
    missed = !socket.connected;
    if (socket.connected && begun) settle(true);
    socket.on(CHAT_SECTION_CHANGED_EVENT, onChange);
    socket.on('connect', onConnect);
    socket.on('disconnect', onDisconnect);
  });
  begun = true;
  return () => {
    stopped = true;
    stopSockets();
    detach();
    if (timer !== null) clearTimeout(timer);
  };
}
