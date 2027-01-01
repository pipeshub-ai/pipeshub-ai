/**
 * What a journey looks through to say that somebody was told nothing: every answer of the API, every event stream, also one that
 * is still open, and every frame of the live-update socket.
 */
import type { CDPSession, Page, Request } from '@playwright/test';

export interface Answer {
  url: string;
  body: string;
}

export interface Answers {
  /**
   * Everything so far. What is still asked for or being read is waited for, and one that can't be read is an error. A stream or a
   * socket that is open is here with what came over it until now.
   */
  all(): Promise<Answer[]>;
}

/** How long something that was asked for may take. */
const WITHIN_MS = 60_000;
/** How far apart the two protocols may tell of one stream. */
const FOLLOWED_MS = 2_000;
/** These send the page somewhere else and hold nothing themselves. A 304 is none of them: what it stands for was shown. */
const REDIRECTS = [301, 302, 303, 307, 308];
const SOCKET = '/socket.io/';
const EVENTS = 'text/event-stream';

/** An event stream, as the browser's own protocol gives it: Playwright has the body of one that has ended, and only that. */
interface Stream {
  url: string;
  first: Buffer;
  later: Buffer[];
}

/**
 * The answers of the API from now on: call it before the page is opened, as a socket or a stream that is open by then is not seen.
 * One that is not looked at could hold the very word a journey says is in none, so none is left out silently but a redirect, and an
 * answer the page broke off and so never had.
 */
export function answersOf(page: Page, withinMs = WITHIN_MS): Answers {
  const whole: Answer[] = [];
  const unread: string[] = [];
  const open = new Map<object, { url: string; done: Promise<unknown>; drop: () => void }>();
  /** The requests whose answer has begun. */
  const begun = new WeakSet<Request>();
  const sockets: { url: string; frames: string[] }[] = [];
  const streams: Stream[] = [];
  /** How many streams of an address the page was given: as many must be among `streams`. */
  const streamed = new Map<string, number>();

  function track(key: object, url: string, reading: Promise<unknown>): void {
    let drop!: () => void;
    const dropped = new Promise<void>((done) => (drop = done));
    const done = Promise.race([reading, dropped]).catch((error: unknown) => void unread.push(`${url}: ${String(error)}`)).finally(() => open.delete(key));
    open.set(key, { url, done, drop });
  }

  async function read(request: Request): Promise<void> {
    const response = await request.response();
    if (!response || REDIRECTS.includes(response.status())) return;
    if (response.status() === 304) throw new Error('the page was told to take what it has');
    if ((response.headers()['content-type'] ?? '').startsWith(EVENTS)) return followed(request.url());
    try {
      whole.push({ url: request.url(), body: await response.text() });
    } catch (error) {
      if (!request.failure()) throw error;
    }
  }

  /** Returns once the stream of `url` that Playwright tells of was told of by the browser's own protocol too. */
  async function followed(url: string): Promise<void> {
    const given = (streamed.get(url) ?? 0) + 1;
    streamed.set(url, given);
    for (const until = Date.now() + FOLLOWED_MS; streams.filter((stream) => stream.url === url).length < given; ) {
      if (Date.now() > until) throw new Error('a stream that was not followed');
      await new Promise((done) => setTimeout(done, 10));
    }
  }

  page.on('request', (request) => {
    if (request.url().includes('/api/')) track(request, request.url(), read(request));
  });
  page.on('response', (response) => void begun.add(response.request()));
  // Where no WebSocket can be had the socket asks again and again, and each of those waits until there is something to say.
  page.on('response', (response) => {
    if (response.url().includes(SOCKET) && response.status() === 200) track(response, response.url(), read(response.request()));
  });
  page.on('websocket', (socket) => {
    const frames: string[] = [];
    sockets.push({ url: socket.url(), frames });
    socket.on('framereceived', ({ payload }) => void frames.push(String(payload)));
  });

  async function watchStreams(): Promise<void> {
    const browser = await page.context().newCDPSession(page);
    const live = new Map<string, Stream>();
    browser.on('Network.responseReceived', ({ requestId, response }) => {
      if (response.mimeType !== EVENTS || !response.url.includes('/api/')) return;
      const stream: Stream = { url: response.url, first: Buffer.alloc(0), later: [] };
      live.set(requestId, stream);
      streams.push(stream);
      track(stream, stream.url, begin(browser, requestId).then((first) => void (stream.first = first)));
    });
    browser.on('Network.dataReceived', ({ requestId, data }) => {
      if (data) live.get(requestId)?.later.push(Buffer.from(data, 'base64'));
    });
    // Another document, which a new address in the same one is not. What the old one had asked for and had no word of is broken off,
    // and nobody says so: neither that it ended nor that it failed. Nothing else is given up.
    browser.on('Page.frameNavigated', ({ frame }) => {
      if (!frame.parentId) for (const [key, { drop }] of open) if (isRequest(key) && !begun.has(key)) drop();
    });
    await browser.send('Network.enable');
    await browser.send('Page.enable');
  }
  const watching = watchStreams();
  // Said by `all`, or by the next page that is opened.
  watching.catch(() => undefined);

  /** Whether nothing was asked for or being read any more, in the time there was. */
  async function settled(): Promise<boolean> {
    const until = Date.now() + withinMs;
    while (open.size > 0 && Date.now() < until) {
      let timer: NodeJS.Timeout | undefined;
      const late = new Promise<void>((done) => (timer = setTimeout(done, until - Date.now())));
      await Promise.race([Promise.all([...open.values()].map(({ done }) => done)), late]);
      clearTimeout(timer);
    }
    return open.size === 0;
  }

  // The browser forgets the answers of a page that is left: they are read before, or named as not read.
  async function beforeLeaving(): Promise<void> {
    await watching;
    if (!(await settled())) unread.push(...[...open.values()].map(({ url }) => `${url}: still open when its page was left`));
  }
  const [goto, reload] = [page.goto.bind(page), page.reload.bind(page)];
  page.goto = async (...to) => {
    await beforeLeaving();
    return goto(...to);
  };
  page.reload = async (...how) => {
    await beforeLeaving();
    return reload(...how);
  };

  return {
    async all() {
      await watching;
      if (!(await settled())) throw new Error(`still no whole answer from ${[...open.values()].map(({ url }) => url).join(', ')}`);
      if (unread.length > 0) throw new Error(`answers that could not be read: ${unread.join('; ')}`);
      return [
        ...whole,
        ...streams.map(({ url, first, later }) => ({ url, body: withWords(Buffer.concat([first, ...later]).toString()) })),
        ...sockets.map(({ url, frames }) => ({ url, body: withWords(frames.join('\n')) })),
      ];
    },
  };
}

/** A stream and a poll of the socket are followed from their answer on, and by that. */
const isRequest = (key: object): key is Request => 'isNavigationRequest' in key;

/** What a stream has held so far, and from then on what comes over it is told with `Network.dataReceived`. */
async function begin(browser: CDPSession, requestId: string): Promise<Buffer> {
  try {
    const { bufferedData } = await browser.send('Network.streamResourceContent', { requestId });
    return Buffer.from(bufferedData, 'base64');
  } catch {
    // It had ended by then, and so has a body.
    const { body, base64Encoded } = await browser.send('Network.getResponseBody', { requestId });
    return Buffer.from(body, base64Encoded ? 'base64' : 'utf8');
  }
}

/**
 * Lines of events, and after them their texts put together: a chat says a word in pieces, one in each event. The pieces of one text
 * are in events of one name, at one place in them.
 */
function withWords(lines: string): string {
  const texts = new Map<string, string>();
  const gather = (value: unknown, place: string): void => {
    if (typeof value === 'string') texts.set(place, (texts.get(place) ?? '') + value);
    else if (value && typeof value === 'object') for (const [key, inner] of Object.entries(value)) gather(inner, `${place}.${key}`);
  };
  let event = '';
  for (const line of lines.split(/\r?\n/)) {
    if (line.startsWith('event:')) event = line;
    // `data: {…}` of a stream, and `42["name",{…}]` of the socket.
    const json = /^(?:data: ?|\d+(?:\/[^,]*,)?\d*)([[{].*)$/.exec(line)?.[1];
    if (!json) continue;
    try {
      const said: unknown = JSON.parse(json);
      gather(said, Array.isArray(said) ? String(said[0]) : event);
    } catch {
      // Not an event of ours: the line itself is there as it came.
    }
  }
  return [lines, ...texts.values()].join('\n');
}
