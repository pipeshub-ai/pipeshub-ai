/**
 * The line drops and comes back. socket.io waits longer and longer between its tries, up to a minute, so a page whose
 * network is back asks for a try at once (`ensureNotificationSocketConnected`). Here socket.io-client is the real one,
 * with its own waiting; only the line under it is played.
 */
import { Transport } from 'engine.io-client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

/** The network and the server behind it. `silent`: packets go out and nothing ever comes back. */
const line = { state: 'up' as 'up' | 'down' | 'silent', tries: 0, open: new Set<PlayedLine>() };

class PlayedLine extends Transport {
  get name() {
    return 'websocket';
  }
  doOpen() {
    line.tries += 1;
    if (line.state === 'silent') return;
    setTimeout(() => {
      if (line.state !== 'up') {
        this.onError('websocket error', undefined);
        return;
      }
      line.open.add(this);
      this.onOpen();
      const handshake = { sid: 'engine', upgrades: [], pingInterval: 25_000, pingTimeout: 20_000, maxPayload: 1e6 };
      this.onPacket({ type: 'open', data: JSON.stringify(handshake) });
    }, 5);
  }
  write(packets: Array<{ type: string; data?: unknown }>) {
    this.writable = false;
    // socket.io's CONNECT packet, looked for now: `drain` empties the list.
    const asksIn = packets.some((p) => p.type === 'message' && String(p.data).startsWith('0'));
    setTimeout(() => {
      this.writable = true;
      this.emitReserved('drain');
      if (asksIn) this.onPacket({ type: 'message', data: '0{"sid":"page"}' });
    }, 5);
  }
  doClose() {
    line.open.delete(this);
  }
  break() {
    line.open.delete(this);
    this.onClose();
  }
}

vi.mock('socket.io-client', async (load) => {
  const real = await load<typeof import('socket.io-client')>();
  return {
    ...real,
    io: (uri: string, options: object) => real.io(uri, { ...options, transports: [PlayedLine as never] }),
  };
});
vi.mock('@/lib/utils/api-base-url', () => ({ getApiBaseUrl: () => 'https://api.example.test' }));

const mod = await import('../notification-socket');

const lineGoes = (state: 'down' | 'silent' = 'down') => {
  line.state = state;
  for (const open of [...line.open]) open.break();
};
const lineIsBack = () => {
  line.state = 'up';
};
/** A page that was connected, and how often it has connected since. */
async function connectedPage() {
  const socket = mod.connectNotificationSocket('token')!;
  let connects = 0;
  socket.on('connect', () => (connects += 1));
  await vi.advanceTimersByTimeAsync(50);
  expect(connects).toBe(1);
  return { socket, connects: () => connects - 1 };
}

beforeEach(() => {
  vi.useFakeTimers();
  vi.spyOn(Math, 'random').mockReturnValue(0.5);
  Object.assign(line, { state: 'up', tries: 0 });
  line.open.clear();
});

afterEach(() => {
  mod.disconnectNotificationSocket();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe('a page whose line is back', () => {
  it('connects at once, though socket.io is still waiting for its next try', async () => {
    const page = await connectedPage();
    lineGoes();
    await vi.advanceTimersByTimeAsync(40_000);
    lineIsBack();
    const tries = line.tries;
    await vi.advanceTimersByTimeAsync(1_000);
    // Still waiting: tries at 2, 6, 14 and 30 s, the next at 62 s.
    expect(line.tries).toBe(tries);

    mod.ensureNotificationSocketConnected();
    await vi.advanceTimersByTimeAsync(50);
    expect(page.connects()).toBe(1);
    expect(page.socket.connected).toBe(true);
    // One try, one connection: nothing of the old wait is left to try again.
    expect(line.tries).toBe(tries + 1);
    await vi.advanceTimersByTimeAsync(20_000);
    expect(line.tries).toBe(tries + 1);
  });

  it('gives up a try that hangs in the old network, and starts a new one', async () => {
    const page = await connectedPage();
    lineGoes('silent');
    await vi.advanceTimersByTimeAsync(3_000);
    const tries = line.tries;
    lineIsBack();
    mod.ensureNotificationSocketConnected();
    await vi.advanceTimersByTimeAsync(50);
    expect(line.tries).toBe(tries + 1);
    expect(page.connects()).toBe(1);
  });

  it('asked twice in the same moment (the tab comes back and so does the network), it tries once', async () => {
    const page = await connectedPage();
    lineGoes();
    await vi.advanceTimersByTimeAsync(40_000);
    lineIsBack();
    const tries = line.tries;
    mod.ensureNotificationSocketConnected();
    mod.ensureNotificationSocketConnected();
    await vi.advanceTimersByTimeAsync(50);
    expect(line.tries).toBe(tries + 1);
    expect(page.connects()).toBe(1);
  });

  it('keeps trying by itself when that try fails too', async () => {
    const page = await connectedPage();
    lineGoes();
    await vi.advanceTimersByTimeAsync(40_000);
    mod.ensureNotificationSocketConnected();
    await vi.advanceTimersByTimeAsync(50);
    expect(page.connects()).toBe(0);
    lineIsBack();
    await vi.advanceTimersByTimeAsync(mod.RECONNECT_DELAY_MS * 1.5);
    expect(page.connects()).toBe(1);
  });

  it('leaves the first connection of the page alone while it is being made', async () => {
    line.state = 'silent';
    mod.connectNotificationSocket('token');
    await vi.advanceTimersByTimeAsync(100);
    mod.ensureNotificationSocketConnected();
    await vi.advanceTimersByTimeAsync(100);
    expect(line.tries).toBe(1);
  });
});
