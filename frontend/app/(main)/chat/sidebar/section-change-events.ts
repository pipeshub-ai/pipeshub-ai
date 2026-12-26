import type { Socket } from 'socket.io-client';
import { onNotificationSocket } from '@/lib/socket/notification-socket';
import { whenPageSettled } from '@/lib/utils/page-opening';

/**
 * The server's socket event to a person whose project chat may have changed section, or come into or left one of
 * their lists: it was shared or unshared, made readable by the project or private again, or moved into or out of a
 * project, here, in another tab or by someone else. It carries the chat's and the project's ids only.
 */
export const CHAT_SECTION_CHANGED_EVENT = 'chatSectionChanged';
/** Events that land this close together read the lists once. */
export const SECTION_CHANGE_SETTLE_MS = 250;
/**
 * A page that opens reads its lists before its socket is up, and a change in between reaches nobody. That is rare, so the
 * read that finds it waits until the page has settled (`whenPageSettled`), and up to `spreadMs` more: people who open the
 * app together would all ask for their lists twice just when the server has the most to do. Tests may set it.
 */
export const FIRST_CONNECT_READ = { spreadMs: 5_000 };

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
   * `at`: when the last of it was heard (`performance.now()`, which no change of the clock moves); a list asked for
   * after that has it already.
   * A rejection is the caller's: the next event or reconnect reads again.
   */
  reread: (changed: ReadonlySet<string>, at: number) => Promise<void>;
  /** Listening stopped with a read still due: the lists may be behind, so whoever shows them next reads them again. */
  leftBehind: () => void;
}

/**
 * Listens on the notification socket, and on each socket that replaces it, for section changes the caller accepts,
 * and reads its lists once for a burst of them, and once more after a read that was already out when one came (it may
 * have read the chat as it was). The server keeps nothing for a socket that is down, so a socket that comes back after
 * a drop, a new one that replaced it, and one that first connects after the caller began listening (and so after its
 * lists were read) also read once, through the same settle; that last one later (`FIRST_CONNECT_READ`), unless a read
 * for something heard meanwhile covers it. Only a socket already up when listening began reads nothing. Returns the stop.
 */
export function listenForSectionChanges({ accepts, reread, leftBehind }: SectionChangeListener): () => void {
  let timer: ReturnType<typeof setTimeout> | null = null;
  let dueAt = 0;
  let heardAt = 0;
  let reading = false;
  let readAgain = false;
  let stopped = false;
  let pending = new Set<string>();
  // A reconnect or a new socket asked for a read of everything: events joining the burst do not narrow it.
  let full = false;

  /** Lets the first connect's read go, while it waits for the page. */
  let letGo: (() => void) | null = null;

  const read = async () => {
    timer = null;
    letGo?.();
    letGo = null;
    if (reading) {
      readAgain = true;
      return;
    }
    reading = true;
    const changed = full ? new Set<string>() : pending;
    pending = new Set();
    full = false;
    try {
      await reread(changed, heardAt);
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
  const settle = (everything = false, waitMs = SECTION_CHANGE_SETTLE_MS, heard = performance.now()) => {
    if (everything) full = true;
    if (stopped) return;
    heardAt = Math.max(heardAt, heard);
    // A burst goes by its first timer; only the first connect's long wait gives way to what is heard meanwhile.
    const due = performance.now() + waitMs;
    if (timer !== null && dueAt <= due) return;
    if (timer !== null) clearTimeout(timer);
    dueAt = due;
    timer = setTimeout(() => void read(), waitMs);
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
  /** A socket has been up since the listening began: from then on a new one means that a line was lost. */
  let wasUp = false;
  const cameUp = () => {
    if (wasUp) {
      settle(true);
      return;
    }
    wasUp = true;
    // Whatever is heard while it waits reads everything, and so covers it.
    full = true;
    const heard = performance.now();
    let waits = true;
    const cancel = whenPageSettled(() => {
      waits = false;
      letGo = null;
      settle(true, Math.random() * FIRST_CONNECT_READ.spreadMs, heard);
    });
    if (waits) letGo = cancel;
  };
  const onConnect = () => {
    if (!missed) return;
    missed = false;
    cameUp();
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
    if (socket.connected && begun) cameUp();
    else if (socket.connected) wasUp = true;
    socket.on(CHAT_SECTION_CHANGED_EVENT, onChange);
    socket.on('connect', onConnect);
    socket.on('disconnect', onDisconnect);
  });
  begun = true;
  return () => {
    stopped = true;
    stopSockets();
    detach();
    if (timer === null && letGo === null) return;
    if (timer !== null) clearTimeout(timer);
    letGo?.();
    leftBehind();
  };
}
